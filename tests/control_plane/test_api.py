"""Tests for the control-plane operator API router."""

import hashlib
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import flag_modified
from starlette.exceptions import HTTPException as StarletteHTTPException

from shared.api import ERROR_CODE_HEADER, TRACE_ID_HEADER
from shared.config import settings
from shared.control_plane.api import create_control_plane_router
from shared.control_plane.api_routes.companies import CompanyUpdateRequest
from shared.control_plane.api_routes.goals import GoalCreateRequest
from shared.control_plane.approval_gate import ApprovalGate, ApprovalRequiredError
from shared.control_plane.approval_use_cases import resolve_approval
from shared.control_plane.bootstrap import ensure_core_runtime_agent_roles
from shared.control_plane.bootstrap_store import SqlAlchemyControlPlaneRoleBootstrapStore
from shared.control_plane.domain.agent_wakeup_adapter import canonical_heartbeat_slot
from shared.control_plane.domain.audit_retention import MAX_DETAIL_ITEMS
from shared.control_plane.domain.lifecycle.agent_run_lifecycle import (
    complete_agent_wakeup_run,
    start_agent_wakeup_run,
)
from shared.control_plane.domain.parent_delivery import verify_intake
from shared.control_plane.domain.work_item import STATE_MACHINE as WORK_ITEM_STATE_MACHINE
from shared.control_plane.evolution_proposal_use_cases import (
    EvolutionProposalApprovalNotFoundError,
    apply_approval_resolution_event_to_linked_proposal,
    record_evolution_proposal_with_audit,
)
from shared.control_plane.execution_models import ExecutionLeaseTable, ExecutionReservationTable
from shared.control_plane.execution_store import SqlAlchemyExecutionGovernanceStore
from shared.control_plane.models import (
    AgentRole,
    AgentRun,
    AgentRunStatus,
    ApprovalCategory,
    ApprovalRequest,
    AuditEvent,
    BudgetPeriod,
    BudgetPolicy,
    BudgetScope,
    BudgetUsage,
    CompanyContext,
    EvolutionProposal,
    EvolutionTier,
    Goal,
    WorkItem,
    WorkItemStatus,
)
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import (
    AgentRunTable,
    ApprovalRequestTable,
    ArtifactTable,
    AuditEventTable,
    BudgetUsageTable,
    CompanyContextTable,
    ControlPlaneEventOutboxTable,
    GoalTable,
    WorkItemTable,
)
from shared.middleware import internal_auth as _internal_auth_mod
from shared.middleware.error_handler import global_exception_handler, http_exception_handler
from shared.schemas.event import EventTypes, event_from_outbox_row


def _session_provider(db_session: AsyncSession):
    @asynccontextmanager
    async def _provider():
        yield db_session
        await db_session.flush()

    return _provider


class _TrackingSession:
    def __init__(self, session: AsyncSession, *, fail_next_commit: bool = False) -> None:
        self._session = session
        self._fail_next_commit = fail_next_commit
        self.commits = 0
        self.rollbacks = 0

    def __getattr__(self, name: str):
        return getattr(self._session, name)

    async def commit(self) -> None:
        self.commits += 1
        if self._fail_next_commit:
            await self._session.flush()
            self._fail_next_commit = False
            raise RuntimeError("Injected commit failure")
        await self._session.commit()

    async def rollback(self) -> None:
        self.rollbacks += 1
        await self._session.rollback()


def _tracking_session_provider(tracking_session: _TrackingSession):
    @asynccontextmanager
    async def _provider():
        yield tracking_session

    return _provider


async def _seed(db_session: AsyncSession):
    stores = ControlPlaneStores(db_session)
    company = await stores.companies.create_company(
        CompanyContext(company_id="cmp_api", name="API Test")
    )
    run = await stores.agent_runs.create_agent_run(
        AgentRun(
            company_id=company.company_id,
            agent_id="dev-agent",
            status=AgentRunStatus.RUNNING,
            trace_id="trace-api",
        )
    )
    approval = await stores.approvals.request_approval(
        ApprovalRequest(
            company_id=company.company_id,
            category=ApprovalCategory.TECHNICAL,
            requested_by="agent:dev-agent",
            source_agent_id="dev-agent",
            proposed_action="Run workflow",
            reason="High risk task",
            risk="External workflow execution",
            rollback_note="Cancel workflow",
            affected_resources=["agentforge:workflow"],
            run_id=run.run_id,
            trace_id="trace-api",
        )
    )
    budget = await stores.budgets.create_budget_policy(
        BudgetPolicy(
            company_id=company.company_id,
            scope=BudgetScope.AGENT,
            scope_id="dev-agent",
            period=BudgetPeriod.DAILY,
            limit_usd=5.0,
        )
    )
    await stores.budgets.record_budget_usage(
        BudgetUsage(
            company_id=company.company_id,
            budget_id=budget.budget_id,
            cost_usd=0.25,
            model="claude-sonnet-4-20250514",
            input_tokens=100,
            output_tokens=20,
            run_id=run.run_id,
            trace_id="trace-api",
        )
    )
    await stores.audit_events.append_audit_event(
        AuditEvent(
            company_id=company.company_id,
            action="agent_run.started",
            target_type="agent_run",
            target_id=run.run_id,
            actor_type="agent",
            actor_id="dev-agent",
            run_id=run.run_id,
            trace_id="trace-api",
            detail={"event_type": "work.execute"},
        )
    )
    await db_session.flush()
    return run, approval


@pytest.mark.asyncio
async def test_control_plane_commands_commit_success_and_rollback_failure(
    db_session: AsyncSession,
):
    tracking_session = _TrackingSession(db_session)
    app = FastAPI()
    app.include_router(
        create_control_plane_router(session_provider=_tracking_session_provider(tracking_session))
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/control-plane/companies",
            json={"company_id": "cmp_uow", "name": "UOW Test"},
        )
        duplicate = await client.post(
            "/api/v1/control-plane/companies",
            json={"company_id": "cmp_uow", "name": "UOW Test"},
        )

    assert created.status_code == 201
    assert duplicate.status_code == 409
    assert tracking_session.commits == 1
    assert tracking_session.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "target_type", "table", "label_field", "action"),
    [
        ("companies", "company", CompanyContextTable, "name", EventTypes.COMPANY_CREATED),
        ("goals", "goal", GoalTable, "title", EventTypes.GOAL_CREATED),
        ("work-items", "work_item", WorkItemTable, "title", EventTypes.WORK_ITEM_CREATED),
    ],
    ids=["company", "goal", "work-item"],
)
async def test_control_plane_create_command_rolls_back_after_commit_failure(
    db_session: AsyncSession,
    route: str,
    target_type: str,
    table: type[CompanyContextTable | GoalTable | WorkItemTable],
    label_field: str,
    action: str,
):
    company_id = "cmp_command_failure"
    companies = ControlPlaneStores(db_session).companies
    if target_type != "company":
        await companies.create_company(CompanyContext(company_id=company_id, name="Command Test"))
        await db_session.commit()

    tracking_session = _TrackingSession(db_session, fail_next_commit=True)
    app = FastAPI()
    app.include_router(
        create_control_plane_router(session_provider=_tracking_session_provider(tracking_session))
    )
    readers = async_sessionmaker(db_session.bind, expire_on_commit=False)
    entity_query = select(table).where(table.company_id == company_id)
    audit_query = select(AuditEventTable)
    outbox_query = select(ControlPlaneEventOutboxTable)
    payload = {"company_id": company_id, label_field: "Create after commit failure"}
    path = f"/api/v1/control-plane/{route}"

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        failed = await client.post(path, json=payload)
        assert failed.status_code == 500
        assert tracking_session.commits == 1

        # Reuse the session so its next commit would persist any unrolled-back writes.
        unrelated_id = "cmp_unrelated_commit"
        await companies.create_company(CompanyContext(company_id=unrelated_id, name="Unrelated"))
        await db_session.commit()
        async with readers() as reader:
            assert await reader.get(CompanyContextTable, unrelated_id) is not None
            assert (await reader.scalars(entity_query)).all() == []
            assert (await reader.scalars(audit_query)).all() == []
            assert (await reader.scalars(outbox_query)).all() == []
        assert tracking_session.rollbacks == 1

        retried = await client.post(path, json=payload)
        assert retried.status_code == 201

    id_field = f"{target_type}_id"
    target_id = retried.json()[id_field]
    async with readers() as reader:
        entity, = (await reader.scalars(entity_query)).all()
        audit, = (await reader.scalars(audit_query)).all()
        assert getattr(entity, id_field) == target_id
        assert getattr(entity, label_field) == payload[label_field]
        assert (audit.company_id, audit.action, audit.target_type, audit.target_id) == (
            company_id, action, target_type, target_id,
        )
        events = (await reader.scalars(outbox_query)).all()
        if target_type == "company":
            event, = events
            assert (event.event_type, event.status) == (action, "pending")
            assert event.payload["audit_event_id"] == audit.audit_event_id
            assert event.payload["company_id"] == company_id
            assert event.payload["target_id"] == target_id
        else:
            assert events == []
    assert tracking_session.commits == 2
    assert tracking_session.rollbacks == 1


@pytest.mark.asyncio
async def test_resource_authorization_checks_path_owner_before_reads_and_commands(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
):
    own, foreign = "cmp_command_operator", "cmp_command_foreign"
    token = "synthetic-command-operator"
    stores = ControlPlaneStores(db_session)
    for company_id in (own, foreign):
        await stores.companies.create_company(CompanyContext(company_id=company_id, name=company_id))
    hidden = await stores.work_items.create_work_item(
        WorkItem(company_id=foreign, title="Foreign work item")
    )
    monkeypatch.setattr(settings, "control_plane_company_id", own)
    monkeypatch.setattr(settings, "control_plane_operators_json", json.dumps([{
        "actor_id": "test-command-operator",
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "companies": [own],
        "scopes": ["control-plane:read", "work:write"],
    }]))

    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"X-Control-Plane-Operator-Token": token},
    ) as client:
        path = f"/api/v1/control-plane/work-items/{hidden.work_item_id}"
        read = await client.get(path)
        mutation = await client.post(path + "/reassign", json={"owner_agent_id": "qa-agent"})
        missing = await client.post(
            "/api/v1/control-plane/work-items/work_missing/reassign",
            json={"owner_agent_id": "qa-agent"},
        )

    assert read.status_code == mutation.status_code == 403
    assert read.json()["detail"] == mutation.json()["detail"] == "operator_scope_denied"
    assert missing.status_code == 404
    assert missing.json()["detail"] == "work_item_not_found"


@pytest.mark.parametrize("text", ["", " ", "\t\n", " operator "])
@pytest.mark.parametrize("padding", ["", "  ", "\t"])
def test_request_text_preserves_field_specific_defaults(text: str, padding: str):
    value = f"{padding}{text}{padding}"
    trimmed = text.strip()
    goal = GoalCreateRequest.model_validate(
        {"title": f"{padding}Goal{padding}", "owner_agent_id": value, "tags": [" a ", value, "a"]}
    )
    assert goal.title == "Goal"
    assert goal.owner_agent_id == (trimmed or None)
    assert goal.tags == (["a", trimmed, "a"] if trimmed else ["a", "a"])
    update = CompanyUpdateRequest.model_validate({"mission": " Test ", "actor_id": value})
    assert update.actor_id == (trimmed or "api")
    if not trimmed:
        with pytest.raises(ValidationError) as error:
            GoalCreateRequest.model_validate({"title": value})
        assert error.value.errors()[0]["loc"] == ("title",)


@pytest.mark.asyncio
async def test_control_plane_api_manages_company_contexts(db_session: AsyncSession):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/control-plane/companies",
            json={
                "company_id": "cmp_public",
                "name": "Wisdoverse Cell",
                "mission": "Operate with agents",
                "metadata": {"stage": "public"},
                "created_by": "human:operator",
            },
        )
        duplicate = await client.post(
            "/api/v1/control-plane/companies",
            json={
                "company_id": "cmp_public",
                "name": "Wisdoverse Cell",
            },
        )
        listed = await client.get(
            "/api/v1/control-plane/companies",
            params={"search": "wisdoverse"},
        )
        fetched = await client.get("/api/v1/control-plane/companies/cmp_public")
        updated = await client.patch(
            "/api/v1/control-plane/companies/cmp_public",
            json={
                "mission": "Run AI-native operations",
                "metadata": {"stage": "public", "region": "global"},
                "actor_id": "human:operator",
            },
        )
        missing = await client.get("/api/v1/control-plane/companies/cmp_missing")
        audit = await client.get(
            "/api/v1/control-plane/audit-events",
            params={"company_id": "cmp_public", "target_type": "company"},
        )

    assert created.status_code == 201
    assert created.json()["company_id"] == "cmp_public"
    assert created.json()["metadata"] == {"stage": "public"}
    assert duplicate.status_code == 409
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert fetched.status_code == 200
    assert fetched.json()["name"] == "Wisdoverse Cell"
    assert updated.status_code == 200
    assert updated.json()["mission"] == "Run AI-native operations"
    assert updated.json()["metadata"] == {"stage": "public", "region": "global"}
    assert missing.status_code == 404
    assert audit.status_code == 200
    assert [event["action"] for event in audit.json()["audit_events"]] == [
        EventTypes.COMPANY_UPDATED,
        EventTypes.COMPANY_CREATED,
    ]


@pytest.mark.asyncio
async def test_control_plane_api_rejects_duplicate_company_template_name(db_session: AsyncSession):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))
    companies_url = "/api/v1/control-plane/companies"
    winner_id = "cmp_template_winner"
    rejected_id = "cmp_template_rejected"

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        winner = await client.post(companies_url, json={
            "company_id": winner_id, "name": "Template Company",
            "metadata": {"template_import": True},
        })
        rejected = await client.post(companies_url, json={
            "company_id": rejected_id, "name": "  TEMPLATE COMPANY  ",
            "metadata": {"template_import": True},
        })
        duplicate = await client.post(companies_url, json={"company_id": winner_id, "name": "Other Company"})

    assert winner.status_code == 201
    assert rejected.status_code == 409
    assert rejected.json()["detail"] == "company_template_name_collision"
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "company_already_exists"

    stores = ControlPlaneStores(db_session)
    (company,) = await stores.companies.list_companies()
    assert (company.company_id, company.name) == (winner_id, "Template Company")
    assert await stores.audit_events.list_audit_events(company_id=rejected_id) == []
    (audit,) = await stores.audit_events.list_audit_events(company_id=winner_id)
    assert (audit.action, audit.target_id) == (EventTypes.COMPANY_CREATED, winner_id)


@pytest.mark.asyncio
async def test_control_plane_api_manages_evolution_proposals(
    db_session: AsyncSession,
):
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(
        CompanyContext(company_id="cmp_evolution", name="Evolution")
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/control-plane/evolution-proposals",
            json={
                "company_id": "cmp_evolution",
                "tier": "L2",
                "scope": "agent-routing",
                "evidence": {"p95_latency_ms": 1200},
                "expected_benefit": "Reduce routing latency",
                "risk": "May change coordinator dispatch behavior",
                "proposed_by": "evolution-module",
            },
        )
        proposal = created.json()
        listed = await client.get(
            "/api/v1/control-plane/evolution-proposals",
            params={"company_id": "cmp_evolution", "tier": "L2"},
        )
        blocked = await client.patch(
            f"/api/v1/control-plane/evolution-proposals/{proposal['proposal_id']}/status",
            params={"company_id": "cmp_evolution"},
            json={"rollout_state": "active", "actor_id": "human:architect"},
        )
        approved = await client.post(
            f"/api/v1/control-plane/approvals/{proposal['approval_id']}/approve",
            json={"resolved_by": "human:architect"},
        )
        fetched_after_approval = await client.get(
            f"/api/v1/control-plane/evolution-proposals/{proposal['proposal_id']}",
            params={"company_id": "cmp_evolution"},
        )
        canary = await client.patch(
            f"/api/v1/control-plane/evolution-proposals/{proposal['proposal_id']}/status",
            params={"company_id": "cmp_evolution"},
            json={"rollout_state": "canary", "actor_id": "human:architect"},
        )
        activated = await client.patch(
            f"/api/v1/control-plane/evolution-proposals/{proposal['proposal_id']}/status",
            params={"company_id": "cmp_evolution"},
            json={"rollout_state": "active", "actor_id": "human:architect"},
        )

    assert created.status_code == 201
    assert proposal["approval_state"] == "pending"
    assert proposal["rollout_state"] == "proposed"
    assert proposal["approval_id"]
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert blocked.status_code == 400
    assert blocked.json()["detail"] == "approval_required"
    assert approved.status_code == 200
    assert fetched_after_approval.status_code == 200
    assert fetched_after_approval.json()["approval_state"] == "approved"
    assert canary.status_code == 200
    assert canary.json()["rollout_state"] == "canary"
    assert activated.status_code == 200
    assert activated.json()["rollout_state"] == "active"


@pytest.mark.asyncio
async def test_control_plane_api_rejects_evolution_proposal_with_missing_approval(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/control-plane/evolution-proposals",
            json={
                "company_id": "cmp_evolution",
                "tier": "L2",
                "scope": "agent-routing",
                "evidence": {"p95_latency_ms": 1200},
                "expected_benefit": "Reduce routing latency",
                "risk": "May change coordinator dispatch behavior",
                "approval_id": "approval_missing",
                "proposed_by": "evolution-module",
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "approval_not_found"
    assert response.headers[ERROR_CODE_HEADER] == "control_plane.approval_not_found"


@pytest.mark.asyncio
async def test_control_plane_api_lists_approves_and_builds_timeline(
    db_session: AsyncSession,
):
    run, approval = await _seed(db_session)
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        runs = await client.get(
            "/api/v1/control-plane/runs",
            params={"company_id": "cmp_api"},
        )
        fetched_run = await client.get(
            f"/api/v1/control-plane/runs/{run.run_id}",
        )
        approvals = await client.get(
            "/api/v1/control-plane/approvals",
            params={"company_id": "cmp_api", "status": "pending"},
        )
        approved = await client.post(
            f"/api/v1/control-plane/approvals/{approval.approval_id}/approve",
            json={"resolved_by": "human:lead"},
        )
        timeline = await client.get(
            "/api/v1/control-plane/timeline",
            params={"company_id": "cmp_api", "run_id": run.run_id},
        )

    assert runs.status_code == 200
    assert runs.json()["runs"][0]["run_id"] == run.run_id
    assert fetched_run.status_code == 200
    assert fetched_run.json()["run_id"] == run.run_id
    assert approvals.status_code == 200
    assert approvals.json()["approvals"][0]["approval_id"] == approval.approval_id
    assert approved.status_code == 200
    assert approved.json()["approved"] is True
    assert timeline.status_code == 200
    item_types = {item["type"] for item in timeline.json()["timeline"]}
    assert {"approval", "audit_event", "budget_usage"}.issubset(item_types)


@pytest.mark.asyncio
async def test_control_plane_api_rejects_invalid_approval_transition(
    db_session: AsyncSession,
):
    _run, approval = await _seed(db_session)
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        approved = await client.post(
            f"/api/v1/control-plane/approvals/{approval.approval_id}/approve",
            json={"resolved_by": "human:lead"},
        )
        rejected = await client.post(
            f"/api/v1/control-plane/approvals/{approval.approval_id}/reject",
            json={"resolved_by": "human:cfo"},
        )

    assert approved.status_code == 200
    assert rejected.status_code == 400
    assert rejected.json()["detail"] == "invalid_approval_transition"
    assert rejected.headers[ERROR_CODE_HEADER] == "control_plane.invalid_approval_transition"


@pytest.mark.asyncio
async def test_control_plane_api_manages_goals_and_work_items(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created_goal = await client.post(
            "/api/v1/control-plane/goals",
            json={
                "company_id": "cmp_goal_api",
                "title": "Ship SPEC control plane",
                "description": "Make goals and work visible",
                "status": "active",
                "owner_agent_id": "pjm-agent",
                "success_metric": "P0 ledger surfaces available",
                "target_value": 100,
                "current_value": 10,
                "tags": ["spec", "p0"],
                "created_by": "human:board",
            },
        )
        goal_id = created_goal.json()["goal_id"]
        listed_goals = await client.get(
            "/api/v1/control-plane/goals",
            params={"company_id": "cmp_goal_api", "status": "active", "search": "SPEC"},
        )
        fetched_goal = await client.get(
            f"/api/v1/control-plane/goals/{goal_id}",
            params={"company_id": "cmp_goal_api"},
        )
        updated_goal = await client.patch(
            f"/api/v1/control-plane/goals/{goal_id}/status",
            params={"company_id": "cmp_goal_api"},
            json={
                "status": "completed",
                "current_value": 100,
                "actor_id": "human:board",
            },
        )
        created_work = await client.post(
            "/api/v1/control-plane/work-items",
            json={
                "company_id": "cmp_goal_api",
                "title": "Expose goal API",
                "description": "Create/list/get/status endpoints",
                "status": "ready",
                "priority": "high",
                "goal_id": goal_id,
                "owner_agent_id": "dev-agent",
                "external_ref": "spec-goal-api",
                "created_by": "human:board",
            },
        )
        work_item_id = created_work.json()["work_item_id"]
        listed_work = await client.get(
            "/api/v1/control-plane/work-items",
            params={
                "company_id": "cmp_goal_api",
                "goal_id": goal_id,
                "priority": "high",
            },
        )
        fetched_work = await client.get(
            f"/api/v1/control-plane/work-items/{work_item_id}",
            params={"company_id": "cmp_goal_api"},
        )
        updated_work = await client.patch(
            f"/api/v1/control-plane/work-items/{work_item_id}/status",
            params={"company_id": "cmp_goal_api"},
            json={
                "status": "running",
                "owner_agent_id": "dev-agent",
                "actor_id": "human:board",
            },
        )
        audits = await client.get(
            "/api/v1/control-plane/audit-events",
            params={"company_id": "cmp_goal_api", "target_type": "work_item"},
        )

    assert created_goal.status_code == 201
    assert created_goal.json()["status"] == "active"
    assert listed_goals.status_code == 200
    assert listed_goals.json()["total"] == 1
    assert fetched_goal.status_code == 200
    assert fetched_goal.json()["goal_id"] == goal_id
    assert updated_goal.status_code == 200
    assert updated_goal.json()["status"] == "completed"
    assert updated_goal.json()["current_value"] == 100
    assert created_work.status_code == 201
    assert created_work.json()["goal_id"] == goal_id
    assert listed_work.status_code == 200
    assert listed_work.json()["work_items"][0]["work_item_id"] == work_item_id
    transitions = listed_work.json()["status_transitions"]
    assert set(transitions) == {status.value for status in WorkItemStatus}
    for status in WorkItemStatus:
        assert transitions[status.value] == sorted(
            target.value for target in WORK_ITEM_STATE_MACHINE.allowed_targets(status)
        )
    assert fetched_work.status_code == 200
    assert fetched_work.json()["work_item_id"] == work_item_id
    assert updated_work.status_code == 200
    assert updated_work.json()["status"] == "running"
    assert audits.status_code == 200
    assert {item["action"] for item in audits.json()["audit_events"]} == {
        EventTypes.WORK_ITEM_CREATED,
        EventTypes.WORK_ITEM_UPDATED,
    }


@pytest.mark.asyncio
async def test_control_plane_api_rejects_goal_with_missing_parent(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/control-plane/goals",
            json={
                "company_id": "cmp_goal_api",
                "title": "Bad child goal",
                "parent_goal_id": "goal_missing",
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "parent_goal_not_found"
    assert response.headers[ERROR_CODE_HEADER] == ("control_plane.parent_goal_not_found")


@pytest.mark.asyncio
async def test_control_plane_api_rejects_invalid_goal_transition(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created_goal = await client.post(
            "/api/v1/control-plane/goals",
            json={
                "company_id": "cmp_goal_transition_api",
                "title": "Cancelled goal",
                "status": "cancelled",
                "created_by": "human:board",
            },
        )
        response = await client.patch(
            f"/api/v1/control-plane/goals/{created_goal.json()['goal_id']}/status",
            params={"company_id": "cmp_goal_transition_api"},
            json={"status": "active", "actor_id": "human:board"},
        )

    assert created_goal.status_code == 201
    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_goal_transition"
    assert response.headers[ERROR_CODE_HEADER] == ("control_plane.invalid_goal_transition")


@pytest.mark.asyncio
async def test_control_plane_api_rejects_work_item_with_missing_goal(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/control-plane/work-items",
            json={
                "company_id": "cmp_goal_api",
                "title": "Bad work item",
                "goal_id": "goal_missing",
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "goal_not_found"
    assert response.headers[ERROR_CODE_HEADER] == "control_plane.goal_not_found"


@pytest.mark.asyncio
async def test_control_plane_api_rejects_work_item_with_missing_dependency(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/control-plane/work-items",
            json={
                "company_id": "cmp_goal_api",
                "title": "Blocked work item",
                "dependencies": ["work_missing"],
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "dependency_not_found"
    assert response.headers[ERROR_CODE_HEADER] == ("control_plane.dependency_not_found")


@pytest.mark.asyncio
async def test_control_plane_api_manages_budget_policies(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/control-plane/budgets/policies",
            json={
                "company_id": "cmp_budget_api",
                "scope": "agent",
                "scope_id": "dev-agent",
                "period": "daily",
                "limit_usd": 12.5,
                "warning_threshold": 0.75,
                "model_allowlist": ["gpt-5.2", "claude-sonnet-4-20250514"],
                "created_by": "human:finance",
                "metadata": {"source": "operator"},
            },
        )
        budget_id = created.json()["budget_id"]
        duplicate_active = await client.post(
            "/api/v1/control-plane/budgets/policies",
            json={
                "company_id": "cmp_budget_api",
                "scope": "agent",
                "scope_id": "dev-agent",
                "period": "daily",
                "limit_usd": 15,
            },
        )
        listed = await client.get(
            "/api/v1/control-plane/budgets/policies",
            params={
                "company_id": "cmp_budget_api",
                "scope": "agent",
                "scope_id": "dev-agent",
                "period": "daily",
                "status": "active",
            },
        )
        fetched = await client.get(
            f"/api/v1/control-plane/budgets/policies/{budget_id}",
            params={"company_id": "cmp_budget_api"},
        )
        updated = await client.patch(
            f"/api/v1/control-plane/budgets/policies/{budget_id}",
            params={"company_id": "cmp_budget_api"},
            json={
                "limit_usd": 20,
                "warning_threshold": 0.6,
                "status": "paused",
                "model_allowlist": ["gpt-5.2"],
                "actor_id": "human:finance",
            },
        )
        usage = await client.get(
            "/api/v1/control-plane/budgets/usage",
            params={"company_id": "cmp_budget_api", "budget_id": budget_id},
        )
        audits = await client.get(
            "/api/v1/control-plane/audit-events",
            params={"company_id": "cmp_budget_api", "target_type": "budget_policy"},
        )
        invalid_scope = await client.post(
            "/api/v1/control-plane/budgets/policies",
            json={
                "company_id": "cmp_budget_api",
                "scope": "agent",
                "period": "daily",
                "limit_usd": 5,
            },
        )

    assert created.status_code == 201
    assert created.json()["scope"] == "agent"
    assert created.json()["scope_id"] == "dev-agent"
    assert created.json()["period"] == "daily"
    assert created.json()["limit_usd"] == 12.5
    assert duplicate_active.status_code == 409
    assert duplicate_active.json()["detail"] == "active_budget_policy_exists"
    assert (
        duplicate_active.headers[ERROR_CODE_HEADER] == "control_plane.active_budget_policy_exists"
    )
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["budget_policies"][0]["budget_id"] == budget_id
    assert fetched.status_code == 200
    assert fetched.json()["metadata"] == {"source": "operator"}
    assert updated.status_code == 200
    assert updated.json()["limit_usd"] == 20
    assert updated.json()["warning_threshold"] == 0.6
    assert updated.json()["status"] == "paused"
    assert updated.json()["model_allowlist"] == ["gpt-5.2"]
    assert usage.status_code == 200
    assert usage.json()["usage"] == []
    assert audits.status_code == 200
    assert {item["action"] for item in audits.json()["audit_events"]} == {
        EventTypes.BUDGET_POLICY_CREATED,
        EventTypes.BUDGET_POLICY_UPDATED,
    }
    assert invalid_scope.status_code == 422


@pytest.mark.asyncio
async def test_control_plane_api_manages_decisions_artifacts_and_timeline(
    db_session: AsyncSession,
):
    run, _approval = await _seed(db_session)
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created_goal = await client.post(
            "/api/v1/control-plane/goals",
            json={"company_id": "cmp_api", "title": "Decision lineage"},
        )
        goal_id = created_goal.json()["goal_id"]
        created_work = await client.post(
            "/api/v1/control-plane/work-items",
            json={
                "company_id": "cmp_api",
                "title": "Produce handoff",
                "goal_id": goal_id,
            },
        )
        work_item_id = created_work.json()["work_item_id"]
        decision = await client.post(
            "/api/v1/control-plane/decisions",
            json={
                "company_id": "cmp_api",
                "title": "Proceed with handoff",
                "rationale": "QA passed and risk is acceptable",
                "run_id": run.run_id,
                "work_item_id": work_item_id,
                "goal_id": goal_id,
                "options": [{"id": "ship", "label": "Ship"}],
                "created_by": "human:lead",
            },
        )
        decision_id = decision.json()["decision_id"]
        listed_decisions = await client.get(
            "/api/v1/control-plane/decisions",
            params={"company_id": "cmp_api", "run_id": run.run_id},
        )
        fetched_decision = await client.get(
            f"/api/v1/control-plane/decisions/{decision_id}",
            params={"company_id": "cmp_api"},
        )
        accepted = await client.patch(
            f"/api/v1/control-plane/decisions/{decision_id}/status",
            params={"company_id": "cmp_api"},
            json={
                "status": "accepted",
                "selected_option": "ship",
                "decided_by": "human:lead",
                "actor_id": "human:lead",
            },
        )
        artifact = await client.post(
            "/api/v1/control-plane/artifacts",
            json={
                "company_id": "cmp_api",
                "artifact_type": "report",
                "title": "Run handoff",
                "uri": "artifact://runs/handoff",
                "run_id": run.run_id,
                "work_item_id": work_item_id,
                "goal_id": goal_id,
                "created_by_agent_id": "dev-agent",
                "created_by": "agent:dev-agent",
            },
        )
        artifacts = await client.get(
            "/api/v1/control-plane/artifacts",
            params={"company_id": "cmp_api", "run_id": run.run_id},
        )
        fetched_artifact = await client.get(
            f"/api/v1/control-plane/artifacts/{artifact.json()['artifact_id']}",
            params={"company_id": "cmp_api"},
        )
        timeline = await client.get(
            "/api/v1/control-plane/timeline",
            params={"company_id": "cmp_api", "run_id": run.run_id},
        )
        empty_trace_timeline = await client.get(
            "/api/v1/control-plane/timeline",
            params={"company_id": "cmp_api", "trace_id": "trace-without-runs"},
        )

    assert decision.status_code == 201
    assert decision.json()["work_item_id"] == work_item_id
    assert listed_decisions.status_code == 200
    assert listed_decisions.json()["decisions"][0]["decision_id"] == decision_id
    assert fetched_decision.status_code == 200
    assert fetched_decision.json()["decision_id"] == decision_id
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "accepted"
    assert accepted.json()["selected_option"] == "ship"
    assert artifact.status_code == 201
    assert artifact.json()["goal_id"] == goal_id
    assert artifacts.status_code == 200
    assert artifacts.json()["artifacts"][0]["artifact_id"] == artifact.json()["artifact_id"]
    assert fetched_artifact.status_code == 200
    assert fetched_artifact.json()["artifact_id"] == artifact.json()["artifact_id"]
    assert timeline.status_code == 200
    assert {"agent_run", "approval", "audit_event", "artifact", "decision"}.issubset(
        {item["type"] for item in timeline.json()["timeline"]}
    )
    assert empty_trace_timeline.status_code == 200
    assert {"artifact", "decision"}.isdisjoint(
        {item["type"] for item in empty_trace_timeline.json()["timeline"]}
    )


@pytest.mark.asyncio
async def test_control_plane_api_rejects_artifact_with_missing_run(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/control-plane/artifacts",
            json={
                "company_id": "cmp_api",
                "artifact_type": "report",
                "title": "Bad artifact",
                "uri": "artifact://runs/missing",
                "run_id": "run_missing",
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "run_not_found"
    assert response.headers[ERROR_CODE_HEADER] == "control_plane.run_not_found"


@pytest.mark.asyncio
async def test_control_plane_api_rejects_decision_with_missing_run(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/control-plane/decisions",
            json={
                "company_id": "cmp_api",
                "title": "Bad decision",
                "rationale": "Missing run should fail",
                "run_id": "run_missing",
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "run_not_found"
    assert response.headers[ERROR_CODE_HEADER] == "control_plane.run_not_found"


@pytest.mark.asyncio
async def test_control_plane_api_creates_frontend_agent_definition(
    db_session: AsyncSession,
):
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(
        CompanyContext(company_id="cmp_agents", name="Agent API Test")
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_agents",
                "agent_id": "growth-researcher",
                "display_name": "Growth Researcher",
                "agent_kind": "organization_role",
                "interaction_mode": "direct",
                "role": "researcher",
                "title": "Market Research Agent",
                "domain": "business",
                "reports_to_agent_id": "ceo",
                "adapter_type": "codex_local",
                "adapter_config": {
                    "model": "gpt-5.4",
                    "cwd": "/workspaces/growth",
                },
                "context_sources": ["control_plane", "feishu"],
                "capabilities": ["market analysis"],
                "responsibilities": ["Find market signals"],
                "subscribed_events": [
                    "work_item.created",
                    "market.signal-requested",
                ],
                "published_events": ["market.signal-detected"],
                "permissions": ["work_items:create"],
                "created_by": "human:board",
            },
        )
        duplicate = await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_agents",
                "agent_id": "growth-researcher",
                "display_name": "Growth Researcher",
            },
        )
        listed = await client.get(
            "/api/v1/control-plane/agents",
            params={"company_id": "cmp_agents", "search": "growth"},
        )
        updated = await client.put(
            "/api/v1/control-plane/agents/growth-researcher",
            json={
                "company_id": "cmp_agents",
                "agent_id": "growth-researcher",
                "display_name": "Growth Research Lead",
                "agent_kind": "organization_role",
                "interaction_mode": "routed",
                "role": "researcher",
                "title": "Market Research Lead",
                "domain": "product",
                "reports_to_agent_id": None,
                "adapter_type": "http",
                "adapter_config": {
                    "base_url": "https://agents.internal",
                    "path": "/growth/request",
                    "model": "gpt-5.4",
                },
                "context_sources": ["control_plane", "gitlab"],
                "capabilities": ["market analysis", "pricing review"],
                "responsibilities": ["Find market signals"],
                "subscribed_events": ["work_item.created"],
                "published_events": ["market.signal-detected"],
                "permissions": ["work_items:create"],
                "created_by": "human:board",
            },
        )
        mismatch = await client.put(
            "/api/v1/control-plane/agents/growth-researcher",
            json={
                "company_id": "cmp_agents",
                "agent_id": "other-agent",
                "display_name": "Other Agent",
            },
        )
        status = await client.patch(
            "/api/v1/control-plane/agents/growth-researcher/status",
            params={"company_id": "cmp_agents"},
            json={"status": "paused", "actor_id": "human:board"},
        )

    assert created.status_code == 201
    assert created.json()["agent_id"] == "growth-researcher"
    assert created.json()["agent_kind"] == "organization_role"
    assert created.json()["interaction_mode"] == "direct"
    assert created.json()["adapter_type"] == "codex_local"
    assert created.json()["context_sources"] == ["control_plane", "feishu"]
    assert created.json()["subscribed_events"] == [
        "work_item.created",
        "market.signal-requested",
    ]
    assert created.json()["published_events"] == ["market.signal-detected"]
    assert duplicate.status_code == 409
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["agents"][0]["reports_to_agent_id"] == "ceo"
    assert listed.json()["agents"][0]["subscribed_events"] == [
        "work_item.created",
        "market.signal-requested",
    ]
    assert updated.status_code == 200
    assert updated.json()["display_name"] == "Growth Research Lead"
    assert updated.json()["interaction_mode"] == "routed"
    assert updated.json()["domain"] == "product"
    assert updated.json()["reports_to_agent_id"] is None
    assert updated.json()["adapter_type"] == "http"
    assert updated.json()["adapter_config"] == {
        "base_url": "https://agents.internal",
        "path": "/growth/request",
        "model": "gpt-5.4",
    }
    assert updated.json()["capabilities"] == ["market analysis", "pricing review"]
    assert mismatch.status_code == 400
    assert mismatch.json()["detail"] == "agent_id_mismatch"
    assert status.status_code == 200
    assert status.json()["status"] == "paused"


@pytest.mark.asyncio
async def test_control_plane_agent_update_rejects_stale_policy(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))
    agents = "/api/v1/control-plane/agents"
    path = f"{agents}/recurring-reviewer"
    policy = {
        "company_id": "cmp_recurring",
        "agent_id": "recurring-reviewer",
        "display_name": "Recurring Reviewer",
        "adapter_type": "process",
        "adapter_config": {
            "heartbeat_enabled": True,
            "heartbeat_interval_seconds": 300,
            "contract_version": "1.0",
            "command": ["review", "path with spaces"],
            "max_cost_usd": 1,
        },
        "permissions": ["work.execute", "adapter:process", "tool:wakeup"],
        "escalation_policy": {"approval_required": True, "reviewers": ["operator"]},
        "budget_policy_id": "budget_recurring",
        "status": "paused",
    }
    company = {"company_id": policy["company_id"]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(agents, json=policy)
        assert created.status_code == 201
        first = (await client.get(path, params=company)).json()
        second = (await client.get(path, params=company)).json()

        revised = {
            **policy,
            "adapter_config": {**policy["adapter_config"], "heartbeat_interval_seconds": 900},
            "budget_policy_id": "budget_revised",
            "permissions": ["work.execute", "adapter:process"],
            "status": "active",
            "expected_updated_at": first["updated_at"],
        }
        saved = await client.put(path, json=revised)
        assert saved.status_code == 200
        assert saved.json()["status"] == "paused"

        stale = await client.put(path, json={**policy, "expected_updated_at": second["updated_at"]})
        assert stale.status_code == 409
        assert stale.json()["detail"] == "agent_role_changed"
        assert stale.headers[ERROR_CODE_HEADER] == "control_plane.agent_role_changed"
        persisted = (await client.get(path, params=company)).json()
        preserved_fields = (
            "adapter_config",
            "budget_policy_id",
            "permissions",
            "escalation_policy",
            "status",
        )
        for field in preserved_fields:
            assert persisted[field] == saved.json()[field]

        retried = await client.put(
            path,
            json={
                **revised,
                "display_name": "New title",
                "expected_updated_at": saved.json()["updated_at"],
            },
        )
        assert retried.status_code == 200
        assert retried.json()["display_name"] == "New title"
        for field in preserved_fields:
            assert retried.json()[field] == saved.json()[field]


@pytest.mark.asyncio
async def test_control_plane_api_edits_bootstrapped_chat_role(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
):
    company = {"company_id": "cmp_seeded_chat"}
    token = "synthetic-chat-role-editor"
    grant = {
        "actor_id": "test-chat-role-editor",
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "companies": [company["company_id"]],
        "scopes": ["control-plane:read", "agent:write"],
    }
    monkeypatch.setattr(settings, "control_plane_operators_json", json.dumps([grant]))
    await ensure_core_runtime_agent_roles(
        SqlAlchemyControlPlaneRoleBootstrapStore(db_session), **company
    )
    audits = ControlPlaneStores(db_session).audit_events
    target = {**company, "target_type": "agent_role", "target_id": "chat-agent"}
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))
    path = "/api/v1/control-plane/agents/chat-agent"

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"X-Control-Plane-Operator-Token": token},
    ) as client:
        fetched = await client.get(path, params=company)
        assert fetched.status_code == 200
        initial = fetched.json()
        assert initial["agent_kind"] == "business_runtime_agent"
        assert initial["interaction_mode"] == "direct"
        edit = {
            key: value
            for key, value in initial.items()
            if key not in {"role_id", "created_at", "updated_at", "status"}
        }
        edit.update(
            display_name="Company Chat", status="paused", expected_updated_at=initial["updated_at"]
        )

        saved = await client.put(path, json=edit)
        assert saved.status_code == 200
        updated = saved.json()
        assert updated == {
            **initial,
            "display_name": "Company Chat",
            "updated_at": updated["updated_at"],
        }
        assert datetime.fromisoformat(updated["updated_at"]).replace(
            tzinfo=UTC
        ) > datetime.fromisoformat(initial["updated_at"]).replace(tzinfo=UTC)
        saved_audits = await audits.list_audit_events(**target)
        assert [event.action for event in saved_audits] == [
            EventTypes.AGENT_ROLE_UPDATED,
            EventTypes.AGENT_ROLE_CREATED,
        ]
        assert saved_audits[0].detail["role_id"] == initial["role_id"]

        with monkeypatch.context() as scoped:
            scoped.setattr(settings, "control_plane_operators_json", json.dumps([
                {**grant, "companies": ["cmp_other_chat"]},
            ]))
            denied = await client.put(
                path,
                params={"company_id": "cmp_other_chat"},
                json={**edit, "display_name": "Foreign Chat", "expected_updated_at": updated["updated_at"]},
            )
        assert denied.status_code == 403
        assert denied.json()["detail"] == "operator_scope_denied"
        assert denied.headers[ERROR_CODE_HEADER] == "control_plane.operator_scope_denied"

        stale = await client.put(path, json={**edit, "display_name": "Stale Chat"})
        assert stale.status_code == 409
        assert stale.json()["detail"] == "agent_role_changed"
        assert stale.headers[ERROR_CODE_HEADER] == "control_plane.agent_role_changed"
        persisted = await client.get(path, params=company)
        assert persisted.status_code == 200
        row = persisted.json()
        assert row == {**updated, "updated_at": row["updated_at"]}
        assert datetime.fromisoformat(row["updated_at"]).replace(tzinfo=UTC) == (
            datetime.fromisoformat(updated["updated_at"]).replace(tzinfo=UTC)
        )
        assert await audits.list_audit_events(**target) == saved_audits


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_kind", "interaction_mode"),
    [
        pytest.param("integration_gateway", "direct", id="legacy-gateway"),
        pytest.param("business_runtime_agent", "internal", id="internal-replacement"),
    ],
)
async def test_control_plane_api_rejects_chat_role_promotion(
    db_session: AsyncSession, agent_kind: str, interaction_mode: str,
):
    seeded_company = {"company_id": "cmp_real_chat"}
    await ensure_core_runtime_agent_roles(
        SqlAlchemyControlPlaneRoleBootstrapStore(db_session), **seeded_company
    )
    await db_session.commit()
    company = {"company_id": "cmp_chat_replacement"}
    audits = ControlPlaneStores(db_session).audit_events
    target = {**company, "target_type": "agent_role", "target_id": "chat-agent"}
    direct_chat = {
        **company,
        "agent_id": "chat-agent",
        "display_name": "Chat Agent",
        "agent_kind": "business_runtime_agent",
        "interaction_mode": "direct",
    }
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))
    agents = "/api/v1/control-plane/agents"
    path = f"{agents}/chat-agent"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        seeded = await client.get(path, params=seeded_company)
        assert seeded.status_code == 200
        seeded_target = {**target, **seeded_company}
        seeded_audits = await audits.list_audit_events(**seeded_target)

        denied_create = await client.post(agents, json=direct_chat)
        assert denied_create.status_code == 422
        missing = await client.put(path, json=direct_chat)
        assert missing.status_code == 404
        assert missing.json()["detail"] == "agent_not_found"
        assert await audits.list_audit_events(**target) == []

        created = await client.post(
            agents,
            json={**direct_chat, "agent_kind": agent_kind, "interaction_mode": interaction_mode},
        )
        assert created.status_code == 201
        fetched = await client.get(path, params=company)
        assert fetched.status_code == 200
        initial = fetched.json()
        initial_audits = await audits.list_audit_events(**target)
        assert [event.action for event in initial_audits] == [EventTypes.AGENT_ROLE_CREATED]

        stale_at = datetime.fromisoformat(initial["updated_at"]) - timedelta(seconds=1)
        stale = await client.put(path, json={**direct_chat, "expected_updated_at": stale_at.isoformat()})
        assert stale.status_code == 409
        assert stale.json()["detail"] == "agent_role_changed"

        rejected = await client.put(
            path, json={**direct_chat, "expected_updated_at": initial["updated_at"]}
        )
        assert rejected.status_code == 422
        assert rejected.json()["detail"] == "invalid_agent_role_contract"
        assert rejected.headers[ERROR_CODE_HEADER] == "control_plane.invalid_agent_role_contract"
        persisted = await client.get(path, params=company)
        assert persisted.status_code == 200
        assert persisted.json() == initial
        assert await audits.list_audit_events(**target) == initial_audits
        assert (await client.get(path, params=seeded_company)).json() == seeded.json()
        assert await audits.list_audit_events(**seeded_target) == seeded_audits


@pytest.mark.asyncio
async def test_control_plane_api_manages_agent_prompt_config(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        initial = await client.get(
            "/api/v1/control-plane/agents/requirement-manager/prompt-config",
            params={"company_id": "cmp_prompt"},
        )
        saved = await client.put(
            "/api/v1/control-plane/agents/requirement-manager/prompt-config",
            params={"company_id": "cmp_prompt"},
            json={
                "system_prompt": "Operate as the requirement intake owner.",
                "updated_by": "human:operator",
                "metadata": {"source": "test"},
            },
        )
        fetched = await client.get(
            "/api/v1/control-plane/agents/requirement-manager/prompt-config",
            params={"company_id": "cmp_prompt"},
        )
        missing = await client.put(
            "/api/v1/control-plane/agents/not-a-real-agent/prompt-config",
            params={"company_id": "cmp_prompt"},
            json={"system_prompt": "Nope"},
        )
        audit = await client.get(
            "/api/v1/control-plane/audit-events",
            params={
                "company_id": "cmp_prompt",
                "target_type": "agent_prompt_config",
            },
        )

    assert initial.status_code == 200
    assert initial.json()["system_prompt"] == ""
    assert saved.status_code == 200
    assert saved.json()["system_prompt"] == "Operate as the requirement intake owner."
    assert saved.json()["updated_by"] == "human:operator"
    assert saved.json()["metadata"] == {"source": "test"}
    assert fetched.status_code == 200
    assert fetched.json()["system_prompt"] == saved.json()["system_prompt"]
    assert missing.status_code == 404
    assert audit.status_code == 200
    events = audit.json()["audit_events"]
    assert events[0]["action"] == EventTypes.AGENT_PROMPT_CONFIG_UPDATED
    assert events[0]["detail"]["prompt_length"] == len(saved.json()["system_prompt"])
    assert saved.json()["system_prompt"] not in str(events[0]["detail"])


@pytest.mark.asyncio
async def test_control_plane_api_separates_agent_kinds(
    db_session: AsyncSession,
):
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(
        CompanyContext(company_id="cmp_agent_kinds", name="Kinds")
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        role_agent = await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_agent_kinds",
                "agent_id": "cto",
                "display_name": "CTO",
                "agent_kind": "organization_role",
                "interaction_mode": "direct",
                "role": "cto",
                "title": "Chief Technology Officer",
                "domain": "engineering",
                "context_sources": ["control_plane", "gitlab"],
            },
        )
        module_agent = await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_agent_kinds",
                "agent_id": "sync-module",
                "display_name": "Sync Module",
                "agent_kind": "capability_module",
                "interaction_mode": "internal",
                "role": "sync-capability",
                "title": "Context Sync Module",
                "domain": "operations",
                "context_sources": ["openproject", "feishu"],
            },
        )
        business_runtime_agent = await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_agent_kinds",
                "agent_id": "qa-agent",
                "display_name": "QA Agent",
                "agent_kind": "business_runtime_agent",
                "interaction_mode": "internal",
                "role": "quality-agent",
                "title": "QA Agent",
                "domain": "quality",
                "context_sources": ["gitlab", "control_plane"],
            },
        )
        invalid_module = await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_agent_kinds",
                "agent_id": "qa-direct",
                "display_name": "QA Direct",
                "agent_kind": "business_runtime_agent",
                "interaction_mode": "direct",
            },
        )
        listed_roles = await client.get(
            "/api/v1/control-plane/agents",
            params={"company_id": "cmp_agent_kinds", "agent_kind": "organization_role"},
        )
        listed_modules = await client.get(
            "/api/v1/control-plane/agents",
            params={"company_id": "cmp_agent_kinds", "agent_kind": "capability_module"},
        )
        listed_business_agents = await client.get(
            "/api/v1/control-plane/agents",
            params={
                "company_id": "cmp_agent_kinds",
                "agent_kind": "business_runtime_agent",
            },
        )

    assert role_agent.status_code == 201
    assert module_agent.status_code == 201
    assert business_runtime_agent.status_code == 201
    assert invalid_module.status_code == 422
    assert listed_roles.json()["total"] == 1
    assert listed_roles.json()["agents"][0]["agent_id"] == "cto"
    assert listed_modules.json()["total"] == 1
    assert listed_modules.json()["agents"][0]["agent_kind"] == "capability_module"
    assert listed_business_agents.json()["total"] == 1
    assert listed_business_agents.json()["agents"][0]["agent_kind"] == "business_runtime_agent"


@pytest.mark.asyncio
async def test_control_plane_api_wakes_process_agent_definition(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_enabled",
        True,
    )
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_allowlist",
        "process:ops-runner",
    )
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(CompanyContext(company_id="cmp_wake", name="Wake Test"))
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_wake",
                "agent_id": "ops-runner",
                "display_name": "Ops Runner",
                "adapter_type": "process",
                "permissions": ["work.execute", "adapter:process", "tool:wakeup"],
                "adapter_config": {
                    "command": [
                        sys.executable,
                        "-c",
                        "import json,sys; data=json.load(sys.stdin); print(data['agent_id'])",
                    ],
                    "timeout_sec": 10,
                    "max_cost_usd": 0,
                },
            },
        )
        wake = await client.post(
            "/api/v1/control-plane/agents/ops-runner/wake",
            json={
                "company_id": "cmp_wake",
                "actor_id": "human:board",
                "trace_id": "trace-wake",
                "input": {"task": "check"},
            },
        )
        runs = await client.get(
            "/api/v1/control-plane/runs",
            params={"company_id": "cmp_wake", "agent_id": "ops-runner"},
        )
        timeline = await client.get(
            "/api/v1/control-plane/timeline",
            params={"company_id": "cmp_wake", "run_id": wake.json()["run"]["run_id"]},
        )

    assert wake.status_code == 200
    assert wake.json()["run"]["status"] == "succeeded"
    assert wake.json()["output"]["stdout"].strip() == "ops-runner"
    assert runs.status_code == 200
    assert runs.json()["runs"][0]["trace_id"] == "trace-wake"
    assert runs.json()["runs"][0]["input_event"]["event_type"] == (
        EventTypes.AGENT_WAKEUP_REQUESTED
    )
    assert runs.json()["runs"][0]["input_event"]["payload"]["trace_id"] == "trace-wake"
    assert runs.json()["runs"][0]["input_event"]["metadata"]["trace_id"] == "trace-wake"
    assert runs.json()["runs"][0]["output_events"][0]["event_type"] == (
        EventTypes.AGENT_WAKEUP_COMPLETED
    )
    assert runs.json()["runs"][0]["output_events"][0]["payload"]["trace_id"] == ("trace-wake")
    assert runs.json()["runs"][0]["output_events"][0]["metadata"]["trace_id"] == ("trace-wake")
    assert (
        runs.json()["runs"][0]["output_events"][0]["payload"]["run_id"]
        == (wake.json()["run"]["run_id"])
    )
    assert timeline.status_code == 200
    assert {"audit_event"}.issubset({item["type"] for item in timeline.json()["timeline"]})


@pytest.mark.asyncio
async def test_control_plane_api_runs_work_item_with_owner_agent(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_enabled",
        True,
    )
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_allowlist",
        "process:work-runner",
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        goal = await client.post(
            "/api/v1/control-plane/goals",
            json={"company_id": "cmp_work_run", "title": "Execute work item"},
        )
        goal_id = goal.json()["goal_id"]
        work_item = await client.post(
            "/api/v1/control-plane/work-items",
            json={
                "company_id": "cmp_work_run",
                "title": "Execute API",
                "status": "ready",
                "goal_id": goal_id,
                "owner_agent_id": "work-runner",
            },
        )
        work_item_id = work_item.json()["work_item_id"]
        await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_work_run",
                "agent_id": "work-runner",
                "display_name": "Work Runner",
                "adapter_type": "process",
                "permissions": ["work.execute", "adapter:process", "tool:wakeup"],
                "adapter_config": {
                    "command": [
                        sys.executable,
                        "-c",
                        (
                            "import json,sys; data=json.load(sys.stdin); "
                            "print(data['work_item_id'] + '|' + "
                            "data['input']['work_item']['title'])"
                        ),
                    ],
                    "timeout_sec": 10,
                    "max_cost_usd": 0,
                },
            },
        )
        executed = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/run",
            json={
                "company_id": "cmp_work_run",
                "actor_id": "human:operator",
                "trace_id": "trace-work-run",
                "input": {"operator_note": "ship"},
            },
        )
        accepted = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/accept",
            json={
                "company_id": "cmp_work_run",
                "artifact_id": executed.json()["evidence_artifact_id"],
                "actor_id": "human:qa",
                "verdict": "accepted",
                "reason": "The process returned the requested work item output.",
            },
        )
        invalid_ids = ("", " ", "acc a", "a" * 49, 1, True)
        invalid_bodies = [{"expected_acceptance_id": value} for value in invalid_ids]
        invalid_bodies.append({"acceptance_id": "acc_old"})
        for body in invalid_bodies:
            invalid = await client.post(
                f"/api/v1/control-plane/work-items/{work_item_id}/close",
                json={"company_id": "cmp_work_run", **body},
            )
            assert invalid.status_code == 422
        closed = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/close",
            json={
                "company_id": "cmp_work_run",
                "status": "completed",
                "actor_id": "human:qa",
                "reason": "Accepted artifact is linked to the successful run.",
            },
        )
        runs = await client.get(
            "/api/v1/control-plane/runs",
            params={"company_id": "cmp_work_run", "agent_id": "work-runner"},
        )
        audits = await client.get(
            "/api/v1/control-plane/audit-events",
            params={"company_id": "cmp_work_run", "target_type": "work_item"},
        )

    assert executed.status_code == 200
    assert executed.json()["work_item"]["status"] == "blocked"
    assert executed.json()["work_item"]["owner_agent_id"] == "work-runner"
    assert executed.json()["run"]["status"] == "succeeded"
    assert executed.json()["run"]["goal_id"] == goal_id
    assert executed.json()["run"]["work_item_id"] == work_item_id
    assert executed.json()["output"]["stdout"].strip() == f"{work_item_id}|Execute API"
    assert accepted.status_code == 200
    assert accepted.json()["acceptance"]["verdict"] == "accepted"
    assert closed.status_code == 200
    assert closed.json()["status"] == "completed"
    assert runs.status_code == 200
    assert runs.json()["runs"][0]["input_event"]["payload"]["work_item_id"] == (work_item_id)
    assert audits.status_code == 200
    status_updates = [
        item["detail"]["status"]
        for item in audits.json()["audit_events"]
        if item["action"] == EventTypes.WORK_ITEM_UPDATED
    ]
    assert set(status_updates) == {"running", "blocked", "completed"}


@pytest.mark.asyncio
async def test_control_plane_api_rejects_work_item_run_without_agent(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        work_item = await client.post(
            "/api/v1/control-plane/work-items",
            json={"company_id": "cmp_work_run_missing_agent", "title": "Unassigned"},
        )
        work_item_id = work_item.json()["work_item_id"]
        executed = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/run",
            json={"company_id": "cmp_work_run_missing_agent"},
        )
        fetched = await client.get(
            f"/api/v1/control-plane/work-items/{work_item_id}",
            params={"company_id": "cmp_work_run_missing_agent"},
        )
        runs = await client.get(
            "/api/v1/control-plane/runs",
            params={"company_id": "cmp_work_run_missing_agent"},
        )

    assert executed.status_code == 400
    assert executed.json()["detail"] == "agent_required"
    assert executed.headers[ERROR_CODE_HEADER] == "control_plane.agent_required"
    assert fetched.json()["status"] == "queued"
    assert runs.json()["runs"] == []


@pytest.mark.asyncio
async def test_control_plane_api_denies_external_execution_without_scopes(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_enabled",
        True,
    )
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_allowlist",
        "process:unscoped-runner",
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        work_item = await client.post(
            "/api/v1/control-plane/work-items",
            json={
                "company_id": "cmp_work_run_unscoped",
                "title": "Do not dispatch without authority",
                "owner_agent_id": "unscoped-runner",
                "status": "ready",
            },
        )
        work_item_id = work_item.json()["work_item_id"]
        await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_work_run_unscoped",
                "agent_id": "unscoped-runner",
                "display_name": "Unscoped Runner",
                "adapter_type": "process",
                "adapter_config": {
                    "command": [sys.executable, "-c", "print('must not run')"],
                    "max_cost_usd": 0,
                },
            },
        )
        denied = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/run",
            json={"company_id": "cmp_work_run_unscoped"},
        )
        fetched = await client.get(
            f"/api/v1/control-plane/work-items/{work_item_id}",
            params={"company_id": "cmp_work_run_unscoped"},
        )
        runs = await client.get(
            "/api/v1/control-plane/runs",
            params={"company_id": "cmp_work_run_unscoped", "agent_id": "unscoped-runner"},
        )

    assert denied.status_code == 403
    assert denied.json()["detail"] == "execution_permission_denied"
    assert fetched.json()["status"] == "ready"
    assert runs.json()["runs"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["run", "retry"])
@pytest.mark.parametrize(
    ("role_status", "owner_agent_id", "executor_id", "detail"),
    [
        ("disabled", "current-owner", "runner", "agent_not_runnable"),
        ("paused", "runner", None, "agent_not_runnable"),
        ("invalid", "current-owner", "runner", "invalid_agent_status"),
    ],
    ids=["disabled-override", "paused-owner", "invalid-stored-status"],
)
async def test_control_plane_api_denies_non_runnable_work_dispatch_without_updates(
    db_session: AsyncSession,
    endpoint: str,
    role_status: str,
    owner_agent_id: str,
    executor_id: str | None,
    detail: str,
):
    company = {"company_id": "cmp_denied_work_dispatch"}
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(CompanyContext(**company, name="Denied Work Dispatch"))
    await stores.agent_registry.create_agent_role(
        AgentRole(**company, agent_id="runner", display_name="Runner", status=role_status)
    )
    await db_session.commit()
    session_factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=session_factory))

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test/api/v1/control-plane"
    ) as client:
        work = await client.post(
            "/work-items",
            json={
                **company,
                "title": "Keep the current assignment",
                "status": "ready",
                "owner_agent_id": owner_agent_id,
                "owner_user_id": "current-user",
            },
        )
        work.raise_for_status()
        path = f"/work-items/{work.json()['work_item_id']}"
        before = await client.get(f"{path}/activity", params=company)
        request = {**company, "agent_id": executor_id} if executor_id else company
        denied = await client.post(f"{path}/{endpoint}", json=request)
        after = await client.get(f"{path}/activity", params=company)
        runs = await client.get("/runs", params=company)
        usage = await client.get("/budgets/usage", params=company)

    assert denied.status_code == 409
    assert denied.json()["detail"] == detail
    for response in (before, after, runs, usage):
        response.raise_for_status()
    assert [entry["data"]["action"] for entry in before.json()["activity"]] == [
        EventTypes.WORK_ITEM_CREATED,
    ]
    assert after.json() == before.json()
    assert runs.json()["runs"] == []
    assert usage.json()["usage"] == []


@pytest.mark.asyncio
async def test_control_plane_api_marks_work_item_failed_when_execution_fails(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_enabled",
        False,
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        work_item = await client.post(
            "/api/v1/control-plane/work-items",
            json={
                "company_id": "cmp_work_run_failure",
                "title": "Blocked local execution",
                "status": "ready",
                "owner_agent_id": "local-runner",
            },
        )
        work_item_id = work_item.json()["work_item_id"]
        await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_work_run_failure",
                "agent_id": "local-runner",
                "display_name": "Local Runner",
                "adapter_type": "process",
                "permissions": ["work.execute", "adapter:process", "tool:wakeup"],
                "adapter_config": {
                    "command": [sys.executable, "-c", "print('no')"],
                    "max_cost_usd": 0,
                },
            },
        )
        executed = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/run",
            json={
                "company_id": "cmp_work_run_failure",
                "trace_id": "trace-work-run-failure",
            },
        )
        fetched = await client.get(
            f"/api/v1/control-plane/work-items/{work_item_id}",
            params={"company_id": "cmp_work_run_failure"},
        )
        runs = await client.get(
            "/api/v1/control-plane/runs",
            params={"company_id": "cmp_work_run_failure", "agent_id": "local-runner"},
        )

    assert executed.status_code == 403
    assert executed.json()["detail"] == "local_adapter_disabled"
    assert fetched.json()["status"] == "failed"
    assert runs.json()["runs"][0]["status"] == "failed"
    assert runs.json()["runs"][0]["work_item_id"] == work_item_id
    assert runs.json()["runs"][0]["error_category"] == "adapter_disabled"


@pytest.mark.asyncio
async def test_control_plane_api_manages_work_item_operations_and_activity(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_enabled",
        True,
    )
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_allowlist",
        "process:ops-runner",
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        goal = await client.post(
            "/api/v1/control-plane/goals",
            json={"company_id": "cmp_work_ops", "title": "Operate work item"},
        )
        goal_id = goal.json()["goal_id"]
        work_item = await client.post(
            "/api/v1/control-plane/work-items",
            json={
                "company_id": "cmp_work_ops",
                "title": "Ship operator path",
                "status": "ready",
                "goal_id": goal_id,
                "owner_agent_id": "ops-runner",
            },
        )
        work_item_id = work_item.json()["work_item_id"]
        await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_work_ops",
                "agent_id": "ops-runner",
                "display_name": "Ops Runner",
                "adapter_type": "process",
                "permissions": ["work.execute", "adapter:process", "tool:wakeup"],
                "adapter_config": {
                    "command": [
                        sys.executable,
                        "-c",
                        "import json,sys; data=json.load(sys.stdin); print(data['run_id'])",
                    ],
                    "timeout_sec": 10,
                    "max_cost_usd": 0,
                },
            },
        )
        executed = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/run",
            json={"company_id": "cmp_work_ops", "trace_id": "trace-work-ops"},
        )
        run_id = executed.json()["run"]["run_id"]
        decision = await client.post(
            "/api/v1/control-plane/decisions",
            json={
                "company_id": "cmp_work_ops",
                "title": "Accept work output",
                "rationale": "Evidence is present",
                "run_id": run_id,
                "work_item_id": work_item_id,
                "goal_id": goal_id,
            },
        )
        artifact = await client.post(
            "/api/v1/control-plane/artifacts",
            json={
                "company_id": "cmp_work_ops",
                "artifact_type": "report",
                "title": "Operator handoff",
                "uri": "artifact://work-ops/handoff",
                "run_id": run_id,
                "work_item_id": work_item_id,
                "goal_id": goal_id,
                "created_by_agent_id": "ops-runner",
            },
        )
        accepted = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/accept",
            json={
                "company_id": "cmp_work_ops",
                "artifact_id": executed.json()["evidence_artifact_id"],
                "actor_id": "human:qa",
                "verdict": "accepted",
                "reason": "The real process completed and its evidence artifact is available.",
            },
        )
        await ControlPlaneStores(db_session).approvals.request_approval(
            ApprovalRequest(
                company_id="cmp_work_ops",
                category=ApprovalCategory.TECHNICAL,
                requested_by="agent:ops-runner",
                source_agent_id="ops-runner",
                proposed_action="Close work item",
                reason="Operator wants final closure",
                risk="Premature closure",
                rollback_note="Reopen the work item",
                affected_resources=["control-plane:work-item"],
                run_id=run_id,
                work_item_id=work_item_id,
                goal_id=goal_id,
                trace_id="trace-work-ops",
            )
        )
        reassigned = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/reassign",
            json={
                "company_id": "cmp_work_ops",
                "owner_agent_id": "qa-agent",
                "actor_id": "human:operator",
                "reason": "QA owns final review",
            },
        )
        blocked = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/block",
            json={
                "company_id": "cmp_work_ops",
                "reason": "Waiting for customer approval",
                "actor_id": "human:operator",
            },
        )
        closed = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/close",
            json={
                "company_id": "cmp_work_ops",
                "status": "completed",
                "reason": "Customer approved",
                "actor_id": "human:operator",
            },
        )
        activity = await client.get(
            f"/api/v1/control-plane/work-items/{work_item_id}/activity",
            params={"company_id": "cmp_work_ops"},
        )
        audits = await client.get(
            "/api/v1/control-plane/audit-events",
            params={"company_id": "cmp_work_ops", "work_item_id": work_item_id},
        )

    assert executed.status_code == 200
    assert decision.status_code == 201
    assert artifact.status_code == 201
    assert accepted.status_code == 200
    assert accepted.json()["acceptance"]["verdict"] == "accepted"
    assert reassigned.status_code == 200
    assert reassigned.json()["owner_agent_id"] == "qa-agent"
    assert blocked.status_code == 200
    assert blocked.json()["status"] == "blocked"
    assert closed.status_code == 200
    assert closed.json()["status"] == "completed"
    assert activity.status_code == 200
    assert activity.json()["work_item"]["work_item_id"] == work_item_id
    activity_types = {item["type"] for item in activity.json()["activity"]}
    assert {"agent_run", "approval", "artifact", "audit_event", "decision"}.issubset(activity_types)
    assert audits.status_code == 200
    audit_details = [
        item["detail"]
        for item in audits.json()["audit_events"]
        if item["action"] == EventTypes.WORK_ITEM_UPDATED
    ]
    assert any(
        detail.get("command") == "reassign" and detail.get("reason") == "QA owns final review"
        for detail in audit_details
    )
    assert any(
        detail.get("command") == "block" and detail.get("reason") == "Waiting for customer approval"
        for detail in audit_details
    )
    assert any(
        detail.get("command") == "close" and detail.get("reason") == "Customer approved"
        for detail in audit_details
    )


@pytest.mark.asyncio
async def test_control_plane_api_retries_work_item_execution(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_enabled",
        True,
    )
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_allowlist",
        "process:retry-runner",
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        work_item = await client.post(
            "/api/v1/control-plane/work-items",
            json={
                "company_id": "cmp_work_retry",
                "title": "Retryable work",
                "owner_agent_id": "retry-runner",
            },
        )
        work_item_id = work_item.json()["work_item_id"]
        await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_work_retry",
                "agent_id": "retry-runner",
                "display_name": "Retry Runner",
                "adapter_type": "process",
                "permissions": ["work.execute", "adapter:process", "tool:wakeup"],
                "adapter_config": {
                    "command": [
                        sys.executable,
                        "-c",
                        (
                            "import json,sys; data=json.load(sys.stdin); "
                            "print(data['input'].get('attempt'))"
                        ),
                    ],
                    "timeout_sec": 10,
                    "max_cost_usd": 0,
                },
            },
        )
        first = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/run",
            json={"company_id": "cmp_work_retry", "input": {"attempt": "first"}},
        )
        retry = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/retry",
            json={"company_id": "cmp_work_retry", "input": {"attempt": "second"}},
        )
        runs = await client.get(
            "/api/v1/control-plane/runs",
            params={"company_id": "cmp_work_retry", "work_item_id": work_item_id},
        )

    assert first.status_code == 200
    assert first.json()["output"]["stdout"].strip() == "first"
    assert retry.status_code == 200
    assert retry.json()["output"]["stdout"].strip() == "second"
    assert runs.status_code == 200
    assert len(runs.json()["runs"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["run", "retry"])
@pytest.mark.parametrize("reviewed", [False, True], ids=["awaiting-review", "accepted"])
async def test_control_plane_api_terminal_work_item_replay_preserves_current_outcome(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    endpoint: str,
    reviewed: bool,
):
    company = {"company_id": "cmp_work_replay"}
    agent_id = "replay-runner"
    effects = tmp_path / "effects.txt"
    monkeypatch.setattr(settings, "control_plane_local_adapter_enabled", True)
    monkeypatch.setattr(settings, "control_plane_local_adapter_allowlist", f"process:{agent_id}")
    session_factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=session_factory))

    transport = ASGITransport(app=app)
    base_url = "http://test/api/v1/control-plane"
    async with AsyncClient(transport=transport, base_url=base_url) as client:
        work = await client.post(
            "/work-items", json={**company, "title": "Replay work", "owner_agent_id": agent_id}
        )
        work.raise_for_status()
        path = f"/work-items/{work.json()['work_item_id']}"
        budget = await client.post(
            "/budgets/policies",
            json={**company, "scope": "company", "period": "daily", "limit_usd": 1},
        )
        budget.raise_for_status()
        agent = await client.post(
            "/agents",
            json={
                **company,
                "agent_id": agent_id,
                "display_name": "Replay Runner",
                "adapter_type": "process",
                "permissions": ["work.execute", "adapter:process", "tool:wakeup"],
                "adapter_config": {
                    "command": [
                        sys.executable,
                        "-c",
                        "import json, sys\n"
                        "from pathlib import Path\n"
                        "attempt = json.load(sys.stdin)['input']['attempt']\n"
                        "with Path(sys.argv[1]).open('a', encoding='utf-8') as marker:\n"
                        "    print(attempt, file=marker)\n"
                        "print(attempt)\n"
                        "sys.exit(attempt == 'first')",
                        str(effects),
                    ],
                    "timeout_sec": 10,
                    "max_cost_usd": 0.1,
                },
            },
        )
        agent.raise_for_status()
        first_request = {
            **company,
            "actor_id": "human:operator",
            "input": {"attempt": "first"},
            "idempotency_key": "first-attempt",
        }
        retry_request = {
            **first_request,
            "input": {"attempt": "second"},
            "idempotency_key": "second-attempt",
        }
        first = await client.post(f"{path}/run", json=first_request)
        assert first.status_code == 502
        assert first.json()["detail"] == "local_adapter_failed"
        failed_work = await client.get(path, params=company)
        failed_work.raise_for_status()
        assert failed_work.json()["status"] == "failed"
        failed_replay = await client.post(
            f"{path}/run", json={**first_request, "require_open_work_item": True},
        )
        assert (failed_replay.status_code, failed_replay.json()["detail"]) == (
            409, "previous_attempt_failed",
        )
        retry = await client.post(f"{path}/retry", json=retry_request)
        retry.raise_for_status()
        original = retry.json()
        artifact_id = original["evidence_artifact_id"]
        assert artifact_id
        assert original["output"]["stdout"].strip() == "second"
        assert original["work_item"]["status"] == "blocked"

        if reviewed:
            review = await client.post(
                f"{path}/accept",
                json={
                    **company,
                    "artifact_id": artifact_id,
                    "verdict": "accepted",
                    "reason": "The retry produced the expected result.",
                },
            )
            review.raise_for_status()
            review_id = review.json()["acceptance"]["acceptance_id"]

        async def snapshot():
            activity = await client.get(f"{path}/activity", params=company)
            activity.raise_for_status()
            charges = await client.get("/budgets/usage", params=company)
            charges.raise_for_status()
            response = await client.get("/operating-metrics", params=company)
            response.raise_for_status()
            metrics = response.json()
            assert metrics["company_id"] == company["company_id"]
            assert metrics["runs"]["total"] == 2
            assert metrics["runs"]["by_status"] == {"failed": 1, "succeeded": 1}
            assert metrics["runs"]["success_rate"] == 0.5
            assert metrics["runs"]["adapter_errors"] == 1
            assert metrics["queue_delay"]["sample_size"] == 1
            assert metrics["costs"]["accepted_outcome_count"] == int(reviewed)
            assert metrics["costs"]["full_cost_usd_total"] == pytest.approx(0.20)
            prometheus = await client.get("/operating-metrics/prometheus", params=company)
            prometheus.raise_for_status()
            assert "control_plane_adapter_errors_total 1" in prometheus.text.splitlines()
            return activity.json(), charges.json()["usage"], effects.read_text(encoding="utf-8")

        before = await snapshot()
        activity, charges, effect_log = before
        assert sorted(
            (entry["data"]["status"], entry["data"]["error_category"])
            for entry in activity["activity"]
            if entry["type"] == "agent_run"
        ) == [("failed", "process_failed"), ("succeeded", None)]
        assert [charge["cost_usd"] for charge in charges] == [0.1, 0.1]
        assert effect_log.splitlines() == ["first", "second"]
        current = activity["work_item"]
        if reviewed:
            assert current["metadata"]["accepted_artifact_id"] == artifact_id
            assert current["metadata"]["acceptance_id"] == review_id

        request = first_request if endpoint == "run" else retry_request
        changed = await client.post(
            f"{path}/{endpoint}", json={**request, "input": {"attempt": "changed"}}
        )
        assert (changed.status_code, changed.headers[ERROR_CODE_HEADER]) == (
            409, "control_plane.idempotency_key_conflict"
        )
        replay = await client.post(f"{path}/{endpoint}", json=request)
        after = await snapshot()

    if reviewed:
        assert (replay.status_code, replay.headers[ERROR_CODE_HEADER]) == (
            409, "control_plane.idempotency_key_conflict"
        )
    elif endpoint == "run":
        assert (replay.status_code, replay.headers[ERROR_CODE_HEADER]) == (
            409, "control_plane.previous_attempt_failed"
        )
        assert replay.json()["detail"] == "previous_attempt_failed"
    else:
        assert replay.status_code == 200
        assert replay.json()["run"] == original["run"]
        assert replay.json()["output"] == original["output"]
        assert replay.json()["work_item"] == current
        assert replay.json()["evidence_artifact_id"] == artifact_id
    assert after == before


@pytest.mark.asyncio
async def test_control_plane_api_rejects_invalid_work_item_operations(
    db_session: AsyncSession,
):
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        work_item = await client.post(
            "/api/v1/control-plane/work-items",
            json={"company_id": "cmp_work_ops_invalid", "title": "Invalid ops"},
        )
        work_item_id = work_item.json()["work_item_id"]
        missing_assignee = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/reassign",
            json={"company_id": "cmp_work_ops_invalid"},
        )
        invalid_close = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/close",
            json={"company_id": "cmp_work_ops_invalid", "status": "running"},
        )
        unreviewed_close = await client.post(
            f"/api/v1/control-plane/work-items/{work_item_id}/close",
            json={
                "company_id": "cmp_work_ops_invalid",
                "status": "completed",
                "reason": "Attempt without an accepted artifact",
            },
        )
        fetched = await client.get(
            f"/api/v1/control-plane/work-items/{work_item_id}",
            params={"company_id": "cmp_work_ops_invalid"},
        )

    assert missing_assignee.status_code == 400
    assert missing_assignee.json()["detail"] == "assignee_required"
    assert invalid_close.status_code == 400
    assert invalid_close.json()["detail"] == "invalid_close_status"
    assert unreviewed_close.status_code == 409
    assert unreviewed_close.json()["detail"] == "accepted_artifact_required"
    assert fetched.json()["status"] == "queued"


@pytest.mark.asyncio
@pytest.mark.parametrize("lease_state", ["running", "recovery_required"])
@pytest.mark.parametrize(
    ("command", "body"),
    [("reassign", {"owner_agent_id": "next-owner"}), ("block", {"reason": "Review needed"})],
)
async def test_control_plane_api_rejects_locked_work_item_operations(
    db_session: AsyncSession, lease_state: str, command: str, body: dict[str, str],
):
    app = FastAPI()
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(Exception, global_exception_handler)
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))
    trace_id = "trace-locked-work"
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test/api/v1/control-plane/", headers={TRACE_ID_HEADER: trace_id},
    ) as client:
        created = await client.post("work-items", json={
            "title": "Locked work", "status": "running", "owner_agent_id": "current-owner",
        })
        assert created.status_code == 201
        work_item_id = created.json()["work_item_id"]
        now = datetime.now(UTC)
        db_session.add(ExecutionLeaseTable(
            execution_id="e" * 64, company_id=created.json()["company_id"],
            resource_id=f"work:{work_item_id}", intent_hash="a" * 64, run_id=work_item_id,
            owner_id="lease-owner", state=lease_state, created_at=now,
            expires_at=now + timedelta(minutes=5),
        ))
        await db_session.commit()
        lease_query = select(ExecutionLeaseTable.__table__)
        before_lease = (await db_session.execute(lease_query)).one()
        path = f"work-items/{work_item_id}"
        audit_params = {"work_item_id": work_item_id}
        before_work = (await client.get(path)).json()
        before_audit = (await client.get("audit-events", params=audit_params)).json()
        assert before_work["status"] == "running"
        assert before_work["owner_agent_id"] == "current-owner"
        assert [event["action"] for event in before_audit["audit_events"]] == [EventTypes.WORK_ITEM_CREATED]

        denied = await client.post(f"{path}/{command}", json=body)

        reason = "execution_control_or_recovery_required"
        code = f"control_plane.{reason}"
        assert denied.status_code == 409, denied.text
        assert denied.headers[ERROR_CODE_HEADER] == code
        assert denied.headers[TRACE_ID_HEADER] == trace_id
        error = denied.json()
        assert error.pop("timestamp")
        assert error == {
            "detail": reason, "code": code, "message": reason, "trace_id": trace_id, "details": None,
        }
        assert (await client.get(path)).json() == before_work
        assert (await client.get("audit-events", params=audit_params)).json() == before_audit
        assert (await db_session.execute(lease_query)).one() == before_lease


@pytest.mark.asyncio
async def test_control_plane_service_actions_require_internal_key(
    db_session: AsyncSession,
):
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(
        CompanyContext(company_id="cmp_internal", name="Internal")
    )
    await stores.agent_registry.create_agent_role(
        AgentRole(
            company_id="cmp_internal",
            agent_id="internal-runner",
            display_name="Internal Runner",
            adapter_type="builtin",
        )
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    with patch.object(_internal_auth_mod, "settings") as mock_settings:
        mock_settings.internal_service_key = "secret-key"
        mock_settings.app_env = "development"
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            missing_wake = await client.post(
                "/api/v1/control-plane/agents/internal-runner/wake",
                json={"company_id": "cmp_internal"},
            )
            missing_scheduler = await client.post(
                "/api/v1/control-plane/scheduler/heartbeats/run-once",
                json={"company_id": "cmp_internal"},
            )
            allowed_wake = await client.post(
                "/api/v1/control-plane/agents/internal-runner/wake",
                json={"company_id": "cmp_internal"},
                headers={"X-Internal-Key": "secret-key"},
            )
            allowed_scheduler = await client.post(
                "/api/v1/control-plane/scheduler/heartbeats/run-once",
                json={"company_id": "cmp_internal"},
                headers={"X-Internal-Key": "secret-key"},
            )

    assert missing_wake.status_code == 401
    assert missing_scheduler.status_code == 401
    assert allowed_wake.status_code == 200
    assert allowed_scheduler.status_code == 200


@pytest.mark.asyncio
async def test_control_plane_api_blocks_wakeup_for_non_runnable_agent_role(
    db_session: AsyncSession,
):
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(
        CompanyContext(company_id="cmp_non_runnable", name="Non Runnable")
    )
    await stores.agent_registry.create_agent_role(
        AgentRole(
            company_id="cmp_non_runnable",
            agent_id="disabled-runner",
            display_name="Disabled Runner",
            adapter_type="builtin",
            status="disabled",
        )
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    with patch.object(_internal_auth_mod, "settings") as mock_settings:
        mock_settings.internal_service_key = "secret-key"
        mock_settings.app_env = "development"
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            wake = await client.post(
                "/api/v1/control-plane/agents/disabled-runner/wake",
                json={"company_id": "cmp_non_runnable"},
                headers={"X-Internal-Key": "secret-key"},
            )
            runs = await client.get(
                "/api/v1/control-plane/runs",
                params={"company_id": "cmp_non_runnable", "agent_id": "disabled-runner"},
            )

    assert wake.status_code == 409
    assert wake.json()["detail"] == "agent_not_runnable"
    assert runs.json()["runs"] == []


@pytest.mark.asyncio
async def test_control_plane_api_runs_due_heartbeat_scheduler(
    db_session: AsyncSession,
):
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(
        CompanyContext(company_id="cmp_heartbeat", name="Heartbeat Test")
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_heartbeat",
                "agent_id": "heartbeat-runner",
                "display_name": "Heartbeat Runner",
                "adapter_type": "builtin",
                "adapter_config": {
                    "heartbeat_enabled": True,
                    "heartbeat_interval_seconds": 60,
                },
            },
        )
        scheduled = await client.post(
            "/api/v1/control-plane/scheduler/heartbeats/run-once",
            json={"company_id": "cmp_heartbeat"},
        )
        repeated = await client.post(
            "/api/v1/control-plane/scheduler/heartbeats/run-once",
            json={"company_id": "cmp_heartbeat"},
        )
        runs = await client.get(
            "/api/v1/control-plane/runs",
            params={"company_id": "cmp_heartbeat", "agent_id": "heartbeat-runner"},
        )
        run_id = scheduled.json()["results"][0]["run_id"]
        audits = await client.get(
            "/api/v1/control-plane/audit-events",
            params={"company_id": "cmp_heartbeat", "run_id": run_id},
        )

    assert created.status_code == 201
    assert scheduled.status_code == 200
    assert scheduled.json()["total"] == 1
    assert scheduled.json()["results"][0]["status"] == "succeeded"
    assert scheduled.json()["results"][0]["agent_id"] == "heartbeat-runner"
    assert repeated.status_code == 200
    assert repeated.json()["results"][0]["status"] == "skipped"
    assert repeated.json()["results"][0]["skipped_reason"] == "interval_not_elapsed"
    assert runs.status_code == 200
    assert len(runs.json()["runs"]) == 1
    run = runs.json()["runs"][0]
    assert run["trigger_event_id"].startswith("evt_")
    assert run["input_event"]["event_id"] == run["trigger_event_id"]
    assert run["input_event"]["metadata"]["trace_id"] == run["trace_id"]
    assert run["output_events"][0]["metadata"]["trace_id"] == run["trace_id"]
    assert run["input_event"]["payload"]["input"]["trigger"] == "heartbeat"
    assert run["input_event"]["payload"]["actor_id"] == "development:board"
    assert audits.status_code == 200
    audit_details = {item["action"]: item["detail"] for item in audits.json()["audit_events"]}
    assert audit_details[EventTypes.AGENT_RUN_STARTED]["trigger"] == ("scheduled_heartbeat")
    assert audit_details[EventTypes.AGENT_RUN_SUCCEEDED]["trigger"] == ("scheduled_heartbeat")


_REVIEW_COMPANY = "cmp_operator_review"
_REVIEW_ACTOR = "test-review-operator"
_HEARTBEAT_REVIEW_AGENT = "reviewed-http-role"
_HEARTBEAT_REVIEW_ROLE = {
    "company_id": _REVIEW_COMPANY,
    "agent_id": _HEARTBEAT_REVIEW_AGENT,
    "display_name": "Reviewed HTTP role",
    "adapter_type": "http",
    "adapter_config": {
        "base_url": "http://executor.invalid",
        "heartbeat_enabled": True,
        "heartbeat_interval_seconds": 300,
        "max_cost_usd": "0.125000",
    },
    "permissions": ["work.execute", "adapter:http", "tool:wakeup"],
    "escalation_policy": {"approval_required": True},
}


async def _request_heartbeat_review(client: AsyncClient) -> dict:
    scheduled = await client.post("scheduler/heartbeats/run-once", json={})
    assert scheduled.status_code == 200
    result, = scheduled.json()["results"]
    assert result["error"] == "execution_approval_required"
    listed = await client.get("approvals", params={"status": "pending"})
    assert listed.status_code == 200
    review, = listed.json()["approvals"]
    assert "execution_work_owner" not in review["metadata"]
    return review


@pytest_asyncio.fixture
async def approval_review_client(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncClient]:
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(
        CompanyContext(company_id=_REVIEW_COMPANY, name="Operator review")
    )
    token = "synthetic-review-operator"
    monkeypatch.setattr(settings, "control_plane_company_id", _REVIEW_COMPANY)
    monkeypatch.setattr(settings, "control_plane_operators_json", json.dumps([{
        "actor_id": _REVIEW_ACTOR,
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "companies": [_REVIEW_COMPANY],
        "scopes": [
            "control-plane:read", "approval:resolve", "work:execute", "work:write", "agent:write",
            "evolution:write",
        ],
    }]))
    monkeypatch.setattr(settings, "internal_service_key", "synthetic-review-internal")
    monkeypatch.setattr(settings, "control_plane_http_adapter_allowlist", "")
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test/api/v1/control-plane/",
        headers={
            "X-Control-Plane-Operator-Token": token,
            "X-Internal-Key": settings.internal_service_key,
        },
    ) as client:
        yield client


@pytest.mark.asyncio
async def test_approval_inbox_cursor_preserves_order_and_scope(
    approval_review_client: AsyncClient, db_session: AsyncSession,
) -> None:
    client = approval_review_client
    stores = ControlPlaneStores(db_session)
    foreign_company = "cmp_foreign_inbox"
    await stores.companies.create_company(
        CompanyContext(company_id=foreign_company, name="Foreign inbox")
    )
    trace_id = "trace-inbox"
    created_at = datetime(2026, 1, 1, tzinfo=UTC)
    anchor = "apr_b".ljust(48, "b")
    approval = ApprovalRequest(
        company_id=_REVIEW_COMPANY,
        category=ApprovalCategory.TECHNICAL,
        requested_by="agent:dev",
        source_agent_id="dev",
        proposed_action="Run workflow",
        reason="Review the workflow",
        risk="External effects",
        rollback_note="Cancel the workflow",
        affected_resources=["workflow"],
        trace_id=trace_id,
        created_at=created_at,
    )
    for fields in (
        {"approval_id": "apr_a"},
        {"approval_id": "apr_c"},
        {"approval_id": anchor},
        {"approval_id": "apr_z", "created_at": created_at - timedelta(seconds=1)},
        {"approval_id": "apr_foreign", "company_id": foreign_company},
        {"approval_id": "apr_other_trace", "trace_id": "trace-other"},
    ):
        await stores.approvals.request_approval(approval.model_copy(update=fields))
    await db_session.commit()

    params = {"status": "pending", "trace_id": trace_id, "limit": 2}
    first = (await client.get("approvals", params=params)).raise_for_status().json()
    assert [row["approval_id"] for row in first["approvals"]] == ["apr_c", anchor]
    assert first["next_cursor"] == anchor
    unfiltered = (await client.get("approvals")).raise_for_status().json()
    empty_filters = await client.get("approvals", params={"trace_id": "", "run_id": "", "work_item_id": ""})
    assert empty_filters.raise_for_status().json() == unfiltered

    rejected = await client.post(f"approvals/{anchor}/reject", json={})
    assert rejected.raise_for_status().json()["approved"] is False
    await stores.approvals.request_approval(approval.model_copy(update={
        "approval_id": "apr_0", "created_at": created_at + timedelta(seconds=1),
    }))
    await db_session.commit()

    last = (await client.get("approvals", params={
        **params, "cursor": first["next_cursor"],
    })).raise_for_status().json()
    assert [row["approval_id"] for row in last["approvals"]] == ["apr_a", "apr_z"]
    assert last["next_cursor"] is None

    empty = await client.get("approvals", params={**params, "cursor": "apr_z", "limit": 1})
    assert empty.raise_for_status().json() == {"approvals": [], "next_cursor": None}

    for cursor in ("apr_unknown", "apr_foreign", "apr_other_trace"):
        invalid = await client.get("approvals", params={**params, "cursor": cursor})
        assert invalid.status_code == 400, cursor
        assert invalid.json() == {"detail": "approval_cursor_invalid"}
        assert invalid.headers[ERROR_CODE_HEADER] == "control_plane.approval_cursor_invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 201}, {"cursor": ""}, {"cursor": "x" * 49}, {"cursor": "a\x00b"}],
    ids=["limit-below-minimum", "limit-above-maximum", "empty-cursor", "oversized-cursor", "nul-in-cursor"],
)
async def test_approval_inbox_pagination_validates_bounds(
    approval_review_client: AsyncClient, params: dict,
) -> None:
    response = await approval_review_client.get("approvals", params=params)
    assert response.status_code == 422


@pytest_asyncio.fixture
async def closed_claim_runner(
    approval_review_client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> tuple[AsyncClient, Path]:
    client = approval_review_client
    agent_id = "closed-claim-runner"
    marker = tmp_path / "dispatch.txt"
    monkeypatch.setattr(settings, "control_plane_local_adapter_enabled", True)
    monkeypatch.setattr(settings, "control_plane_local_adapter_allowlist", f"process:{agent_id}")
    await ControlPlaneStores(db_session).budgets.create_budget_policy(BudgetPolicy(
        company_id=_REVIEW_COMPANY, scope=BudgetScope.COMPANY, period=BudgetPeriod.DAILY, limit_usd=1,
    ))
    (await client.post("agents", json={
        "agent_id": agent_id,
        "display_name": "Closed claim runner",
        "adapter_type": "process",
        "permissions": ["work.execute", "adapter:process", "tool:wakeup"],
        "adapter_config": {
            "command": [
                sys.executable, "-c",
                "import json, sys\n"
                "from pathlib import Path\n"
                "with Path(sys.argv[1]).open('a', encoding='utf-8') as marker:\n"
                "    print('dispatch', file=marker)\n"
                "sys.exit(json.load(sys.stdin)['input'].get('fail', False))",
                str(marker),
            ],
            "timeout_sec": 10,
            "max_cost_usd": 0.1,
        },
    })).raise_for_status()
    return client, marker


async def _close_work_before_claim(client: AsyncClient, *, approval_required: bool = False) -> dict:
    work = (await client.post("work-items", json={
        "title": "Close before claim",
        "status": "ready",
        "owner_agent_id": "closed-claim-runner",
        "approval_required": approval_required,
    })).raise_for_status().json()
    work_item_id = work["work_item_id"]
    runs = await client.get("runs", params={"work_item_id": work_item_id})
    assert runs.raise_for_status().json()["runs"] == []
    closed = await client.post(f"work-items/{work_item_id}/close", json={"status": "failed"})
    assert closed.raise_for_status().json()["status"] == "failed"
    return closed.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["run", "retry"])
@pytest.mark.parametrize("approval_required", [False, True], ids=["direct", "approval-required"])
async def test_guard_rejects_claim_after_failed_close(
    closed_claim_runner: tuple[AsyncClient, Path], db_session: AsyncSession,
    endpoint: str, approval_required: bool,
) -> None:
    client, marker = closed_claim_runner
    closed = await _close_work_before_claim(client, approval_required=approval_required)
    work_item_id = closed["work_item_id"]
    path = f"work-items/{work_item_id}"
    before = (await client.get(path)).raise_for_status().json()
    denied = await client.post(f"{path}/{endpoint}", json={"require_open_work_item": True})

    assert (denied.status_code, denied.json().get("detail")) == (409, "work_item_closed")
    assert not marker.exists()
    assert (await client.get(path)).raise_for_status().json() == before
    for column in (
        ApprovalRequestTable.approval_id, AgentRunTable.run_id, ExecutionLeaseTable.execution_id,
        BudgetUsageTable.usage_id, ExecutionReservationTable.execution_id, ArtifactTable.artifact_id,
    ):
        assert await db_session.scalar(select(column)) is None
    audits = await client.get("audit-events", params={"target_type": "execution"})
    audit, = audits.raise_for_status().json()["audit_events"]
    assert audit["action"] == "execution.denied"
    assert audit["target_id"] == f"work:{work_item_id}"
    assert audit["detail"] == {"reason": "work_item_closed", "external_dispatch": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["run", "retry"])
@pytest.mark.parametrize("guard", [{}, {"require_open_work_item": False}], ids=["omitted", "false"])
async def test_manual_execution_can_restart_failed_work(
    closed_claim_runner: tuple[AsyncClient, Path], endpoint: str, guard: dict,
) -> None:
    client, marker = closed_claim_runner
    closed = await _close_work_before_claim(client)
    response = await client.post(f"work-items/{closed['work_item_id']}/{endpoint}", json=guard)

    assert response.raise_for_status().json()["run"]["status"] == "succeeded"
    assert marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["run", "retry"])
@pytest.mark.parametrize("fail", [False, True], ids=["succeeded", "failed"])
@pytest.mark.parametrize(
    "owner_agent_id,owner_user_id",
    [("other-owner", "work-owner"), (None, None), ("closed-claim-runner", "work-owner")],
    ids=["other-owner", "unassigned", "executor-owned"],
)
async def test_manual_execution_preserves_work_owner(
    closed_claim_runner: tuple[AsyncClient, Path], endpoint: str, fail: bool,
    owner_agent_id: str | None, owner_user_id: str | None,
) -> None:
    client, marker = closed_claim_runner
    agent_id = "closed-claim-runner"
    owners = {"owner_agent_id": owner_agent_id, "owner_user_id": owner_user_id}
    created = await client.post("work-items", json={"title": "Run assigned work", **owners})
    work = created.raise_for_status().json()
    path = f"work-items/{work['work_item_id']}"
    runs_params = {"work_item_id": work["work_item_id"]}
    body = {"agent_id": agent_id, "input": {"fail": fail}, "idempotency_key": "execute-work"}

    first = await client.post(f"{path}/{endpoint}", json=body)
    assert first.status_code == (502 if fail else 200)
    if fail:
        assert first.json()["detail"] == "local_adapter_failed"
    else:
        assert first.json()["evidence_artifact_id"]
    settled = (await client.get(path)).raise_for_status().json()
    assert settled["status"] == ("failed" if fail else "blocked")
    run, = (await client.get("runs", params=runs_params)).raise_for_status().json()["runs"]
    assert run["agent_id"] == agent_id
    assert run["status"] == ("failed" if fail else "succeeded")

    replay = await client.post(f"{path}/{endpoint}", json=body)
    expected_replay = (409, "previous_attempt_failed") if fail else (200, None)
    assert (
        (replay.status_code, replay.json().get("detail")),
        {field: settled[field] for field in owners},
    ) == (expected_replay, owners)
    if not fail:
        original_receipt, replayed = first.json(), replay.json()
        for field in ("run", "output", "evidence_artifact_id"):
            assert replayed[field] == original_receipt[field]
        assert replayed["work_item"] == settled
    assert (await client.get(path)).raise_for_status().json() == settled

    reassigned = await client.post(f"{path}/reassign", json={"owner_agent_id": "next-owner"})
    assert reassigned.raise_for_status().json()["owner_agent_id"] == "next-owner"
    conflict = await client.post(f"{path}/{endpoint}", json=body)
    assert (conflict.status_code, conflict.json()["detail"]) == (409, "idempotency_key_conflict")
    assert (await client.get("runs", params=runs_params)).raise_for_status().json()["runs"] == [run]
    assert marker.read_text(encoding="utf-8").splitlines() == ["dispatch"]


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["run", "retry"])
@pytest.mark.parametrize("value", ["false", 1, None])
async def test_open_work_guard_requires_boolean(
    closed_claim_runner: tuple[AsyncClient, Path], endpoint: str, value: object,
) -> None:
    client, marker = closed_claim_runner
    closed = await _close_work_before_claim(client)
    response = await client.post(
        f"work-items/{closed['work_item_id']}/{endpoint}", json={"require_open_work_item": value},
    )

    assert response.status_code == 422
    assert not marker.exists()


@pytest_asyncio.fixture
async def scheduled_http_review(approval_review_client: AsyncClient) -> tuple[AsyncClient, dict]:
    created = await approval_review_client.post("agents", json=_HEARTBEAT_REVIEW_ROLE)
    assert created.status_code == 201
    return approval_review_client, await _request_heartbeat_review(approval_review_client)


async def _work_for_approval(
    client: AsyncClient, owner_agent_id: str | None, owner_user_id: str | None, *, linked: bool = True,
) -> dict:
    for agent_id in (_HEARTBEAT_REVIEW_AGENT, "other-owner"):
        created = await client.post("agents", json={
            **_HEARTBEAT_REVIEW_ROLE, "agent_id": agent_id, "escalation_policy": {},
        })
        assert created.status_code == 201
    goal_id = None
    if linked:
        goal = await client.post("goals", json={"title": "Review work execution"})
        assert goal.status_code == 201
        goal_id = goal.json()["goal_id"]
    work = await client.post("work-items", json={
        "title": "Approval required",
        "description": "Private work item description.",
        "goal_id": goal_id,
        "owner_agent_id": owner_agent_id,
        "owner_user_id": owner_user_id,
        "approval_required": True,
        "status": "ready",
    })
    assert work.status_code == 201
    return work.json()


async def _assert_review_after_reassignment(
    client: AsyncClient, work: dict, reviews: list[dict], change: dict,
) -> None:
    before = await client.get("operating-metrics")
    assert before.status_code == 200
    reassigned = await client.post(f"work-items/{work['work_item_id']}/reassign", json=change)
    assert reassigned.status_code == 200
    assert reassigned.json()["status"] == "awaiting_approval"
    for field in ("owner_agent_id", "owner_user_id"):
        assert reassigned.json()[field] == change.get(field, work[field])
    after = await client.get("operating-metrics")
    assert after.status_code == 200
    pending = await client.get("approvals", params={"status": "pending"})
    assert pending.status_code == 200
    assert pending.json()["approvals"] == reviews
    runs = await client.get("runs")
    assert runs.status_code == 200
    assert runs.json()["runs"] == []
    assert (
        before.json()["work_items"]["approval_blocked"],
        after.json()["work_items"]["approval_blocked"],
    ) == (1, 0)
    for review in reviews:
        assert review["source_agent_id"] == _HEARTBEAT_REVIEW_AGENT
        for field in ("company_id", "work_item_id", "goal_id"):
            assert review[field] == work[field]
        assert review["metadata"]["execution_work_owner"] == {
            "owner_agent_id": work["owner_agent_id"], "owner_user_id": work["owner_user_id"],
        }
        assert work["description"] not in json.dumps(review["metadata"])


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_agent_id", ["other-owner", None, _HEARTBEAT_REVIEW_AGENT])
@pytest.mark.parametrize("endpoint,input_size", [
    ("run", 1), ("run", MAX_DETAIL_ITEMS), ("run", MAX_DETAIL_ITEMS + 1),
    ("retry", 1), ("retry", MAX_DETAIL_ITEMS),
])
async def test_approval_blocked_tracks_reviewed_owner(
    approval_review_client: AsyncClient, owner_agent_id: str | None, endpoint: str, input_size: int,
):
    client = approval_review_client
    executor = _HEARTBEAT_REVIEW_AGENT
    work = await _work_for_approval(client, owner_agent_id, None)
    uri = f"work-items/{work['work_item_id']}/{endpoint}"
    payload = {f"k{i:03d}": i for i in range(input_size)}
    request = {
        "agent_id": None if owner_agent_id == executor else executor,
        "input": {"work_item": {"owner_agent_id": "unreviewed"}, **payload},
    }
    denied = await client.post(uri, json=request)
    assert denied.status_code == 403
    assert denied.json()["detail"] == "execution_approval_required"
    pending = {"status": "pending"}
    listed = await client.get("approvals", params=pending)
    assert listed.status_code == 200
    review, = listed.json()["approvals"]
    parameters = review["metadata"]["reviewed_parameters"]
    assert len(parameters) <= MAX_DETAIL_ITEMS + 1
    assert parameters.get("_truncated_items", 0) == max(0, input_size + 1 - MAX_DETAIL_ITEMS)
    if input_size < MAX_DETAIL_ITEMS:
        assert parameters["work_item"]["owner_agent_id"] == owner_agent_id
        assert parameters["work_item"]["work_item_id"] == work["work_item_id"]
    else:
        assert "work_item" not in parameters

    if input_size > MAX_DETAIL_ITEMS:
        last_key = max(payload)
        assert last_key not in parameters
        request["input"][last_key] = -1
        changed = await client.post(uri, json=request)
        assert changed.status_code == 403
        assert changed.json()["detail"] == "execution_approval_required"
        listed = await client.get("approvals", params=pending)
        reviews = listed.json()["approvals"]
        assert len(reviews) == 2 and review in reviews
        assert all(r["metadata"]["reviewed_parameters"] == parameters for r in reviews)
        assert len({r["metadata"]["execution_intent_hash"] for r in reviews}) == 2

    new_owner = "other-owner" if owner_agent_id == executor else executor
    await _assert_review_after_reassignment(client, work, listed.json()["approvals"], {"owner_agent_id": new_owner})


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_user_id", [None, "original-user"])
@pytest.mark.parametrize("source", ["run", "wake-empty", "wake-client-input"])
async def test_approval_blocked_tracks_reviewed_user_owner(
    approval_review_client: AsyncClient, owner_user_id: str | None, source: str,
):
    client = approval_review_client
    executor = _HEARTBEAT_REVIEW_AGENT
    work = await _work_for_approval(client, "other-owner", owner_user_id, linked=source != "wake-empty")
    work_item_id = work["work_item_id"]
    if source == "run":
        denied = await client.post(f"work-items/{work_item_id}/run", json={"agent_id": executor})
    else:
        wake_input = {}
        if source == "wake-client-input":
            wake_input["work_item"] = {
                "company_id": _REVIEW_COMPANY,
                "work_item_id": work_item_id,
                "owner_agent_id": executor,
                "owner_user_id": "new-user",
            }
        denied = await client.post(f"agents/{executor}/wake", json={
            "work_item_id": work_item_id, "goal_id": work["goal_id"], "input": wake_input,
        })
    assert denied.status_code == 403
    assert denied.json()["detail"] == "execution_approval_required"
    listed = await client.get("approvals", params={"status": "pending"})
    assert listed.status_code == 200
    review, = listed.json()["approvals"]
    await _assert_review_after_reassignment(client, work, [review], {"owner_user_id": "new-user"})


@pytest.mark.asyncio
@pytest.mark.parametrize("goal_link", ["null", "omitted", "matched"])
async def test_approval_blocked_excludes_unlinked_manual_review(
    approval_review_client: AsyncClient, goal_link: str,
):
    client = approval_review_client
    redacted = goal_link == "matched"
    user = "password=synthetic-fixture" if redacted else "current-user"
    work = await _work_for_approval(client, None, user)
    request = {"work_item_id": work["work_item_id"]}
    if goal_link != "omitted":
        request["goal_id"] = work["goal_id"] if redacted else None
    denied = await client.post(f"agents/{_HEARTBEAT_REVIEW_AGENT}/wake", json=request)
    assert denied.status_code == 403
    assert denied.json()["detail"] == "execution_approval_required"
    listed = await client.get("approvals", params={"status": "pending"})
    review, = listed.json()["approvals"]
    owner = review["metadata"]["execution_work_owner"]
    assert owner["owner_agent_id"] is None
    if redacted:
        assert user not in listed.text
        assert owner["owner_user_id"] == "[REDACTED]"
        assert review["goal_id"] == work["goal_id"]
    else:
        assert owner["owner_user_id"] == user
        assert review["goal_id"] is None and work["goal_id"] is not None
    metrics = await client.get("operating-metrics")
    assert metrics.json()["work_items"]["approval_blocked"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_required", [True, False], ids=["approval-required", "direct"])
async def test_manual_wake_rejects_conflicting_work_item_goal(
    approval_review_client: AsyncClient, db_session: AsyncSession, approval_required: bool,
) -> None:
    client = approval_review_client
    agent_id = "goal-reviewer"
    (await client.post("agents", json={
        "agent_id": agent_id, "display_name": "Goal reviewer", "adapter_type": "builtin",
    })).raise_for_status()
    goal = (await client.post("goals", json={"title": "Work goal"})).raise_for_status().json()
    other_goal = (await client.post("goals", json={"title": "Other goal"})).raise_for_status().json()
    stores = ControlPlaneStores(db_session)
    await stores.budgets.create_budget_policy(BudgetPolicy(
        company_id=_REVIEW_COMPANY, scope=BudgetScope.GOAL, scope_id=other_goal["goal_id"],
        period=BudgetPeriod.TOTAL, limit_usd=1,
    ))
    work = (await client.post("work-items", json={
        "title": "Goal review", "goal_id": goal["goal_id"], "status": "ready",
        "owner_agent_id": agent_id, "approval_required": approval_required,
    })).raise_for_status().json()
    work_item_id = work["work_item_id"]
    work_path = f"work-items/{work_item_id}"
    before_work = (await client.get(work_path)).raise_for_status().json()
    before_audits = (await client.get("audit-events")).raise_for_status().json()["audit_events"]

    denied = await client.post(f"agents/{agent_id}/wake", json={
        "work_item_id": work_item_id, "goal_id": other_goal["goal_id"],
    })

    assert denied.status_code == 400
    assert denied.json()["detail"] == "link_mismatch"
    assert denied.headers[ERROR_CODE_HEADER] == "control_plane.link_mismatch"
    assert (await client.get(work_path)).raise_for_status().json() == before_work
    for column in (
        ApprovalRequestTable.approval_id, AgentRunTable.run_id, ExecutionLeaseTable.execution_id,
        BudgetUsageTable.usage_id, ExecutionReservationTable.execution_id, ArtifactTable.artifact_id,
    ):
        assert await db_session.scalar(select(column)) is None
    audit, *remaining = (await client.get("audit-events")).raise_for_status().json()["audit_events"]
    assert remaining == before_audits
    assert audit["action"] == "execution.denied"
    assert audit["actor_id"] == _REVIEW_ACTOR
    assert audit["target_type"] == "execution"
    assert audit["target_id"] == f"work:{work_item_id}"
    assert audit["detail"] == {"reason": "link_mismatch", "external_dispatch": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True], ids=["succeeded", "failed"])
@pytest.mark.parametrize("goal_link", ["omitted", "null", "matched"])
async def test_manual_wake_settles_linked_work_item(
    closed_claim_runner: tuple[AsyncClient, Path], fail: bool, goal_link: str,
) -> None:
    client, marker = closed_claim_runner
    agent_id = "closed-claim-runner"
    owners = {"owner_agent_id": "other-owner", "owner_user_id": "work-owner"}
    goal = (await client.post("goals", json={"title": "Review manual wake"})).raise_for_status().json()
    work = (await client.post("work-items", json={
        "title": "Review manual wake", "status": "ready", "goal_id": goal["goal_id"], **owners,
    })).raise_for_status().json()
    work_item_id = work["work_item_id"]
    payload = {"fail": fail, "work_item": {"title": "Caller input"}}
    request = {"work_item_id": work_item_id, "input": payload, "actor_id": "claimed-operator"}
    if goal_link != "omitted":
        request["goal_id"] = work["goal_id"] if goal_link == "matched" else None

    response = await client.post(f"agents/{agent_id}/wake", json=request)

    # Find the run and work item without a receipt from the wake request.
    runs = await client.get("runs", params={"work_item_id": work_item_id})
    run, = runs.raise_for_status().json()["runs"]
    current = (await client.get(f"work-items/{work_item_id}")).raise_for_status().json()
    assert run["agent_id"] == agent_id
    assert run["work_item_id"] == work_item_id
    assert run["goal_id"] == request.get("goal_id")
    assert run["status"] == ("failed" if fail else "succeeded")
    event = run["input_event"]["payload"]
    assert event["input"] == payload
    assert event["trigger"] == "manual_wakeup"
    assert event["actor_id"] == _REVIEW_ACTOR
    assert marker.read_text(encoding="utf-8").splitlines() == ["dispatch"]

    result = response.json()
    if fail:
        assert (response.status_code, result["detail"]) == (502, "local_adapter_failed")
    else:
        assert response.status_code == 200
        assert set(result) == {"run", "output", "evidence_artifact_id"}
        assert result["run"] == run
        assert result["output"]["status"] == "recorded"
        assert result["evidence_artifact_id"]

    final_status = "failed" if fail else "blocked"
    assert current["status"] == final_status
    assert current["goal_id"] == work["goal_id"]
    assert {field: current[field] for field in owners} == owners
    audits = await client.get("audit-events", params={"target_type": "work_item", "target_id": work_item_id})
    updates = [
        (audit["detail"]["status"], audit["actor_id"])
        for audit in audits.raise_for_status().json()["audit_events"]
        if audit["action"] == EventTypes.WORK_ITEM_UPDATED
    ]
    assert sorted(updates) == [(final_status, _REVIEW_ACTOR), ("running", _REVIEW_ACTOR)]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True], ids=["succeeded", "failed"])
async def test_keyed_manual_wake_replays_review_and_run(
    closed_claim_runner: tuple[AsyncClient, Path], monkeypatch: pytest.MonkeyPatch, fail: bool,
) -> None:
    client, marker = closed_claim_runner
    work = await _work_for_approval(client, "other-owner", "work-owner")
    work_item_id = work["work_item_id"]
    work_path = f"work-items/{work_item_id}"
    wake_path = "agents/closed-claim-runner/wake"
    headers = {"Idempotency-Key": "k" * 128}
    payload = {"fail": fail, "work_item": {"owner_agent_id": "closed-claim-runner"}}
    request = {"work_item_id": work_item_id, "input": payload, "actor_id": "claimed-operator"}
    pending = {"status": "pending"}

    for submission in (request, {**request, "goal_id": None}):
        response = await client.post(wake_path, headers=headers, json=submission)
        assert (response.status_code, response.json()["detail"]) == (403, "execution_approval_required")
    review, = (await client.get("approvals", params=pending)).raise_for_status().json()["approvals"]
    assert review["requested_by"] == _REVIEW_ACTOR
    assert review["metadata"]["execution_namespace"] == "manual_wakeup"
    assert review["metadata"]["execution_work_owner"] == {
        "owner_agent_id": "other-owner", "owner_user_id": "work-owner",
    }
    assert not marker.exists()
    approved = await client.post(f"approvals/{review['approval_id']}/approve", json={})
    assert approved.raise_for_status().json()["status"] == "approved"

    original = await client.post(wake_path, headers=headers, json=request)
    settled = (await client.get(work_path)).raise_for_status().json()
    evidence = {"work_item_id": work_item_id}
    work_audit = {"target_type": "work_item", "target_id": work_item_id}
    audits = (await client.get("audit-events", params=work_audit)).raise_for_status().json()
    charges = (await client.get("budgets/usage")).raise_for_status().json()["usage"]

    replay = await client.post(
        wake_path, headers=headers, json={**request, "goal_id": None, "actor_id": "another-claim"},
    )
    run, = (await client.get("runs", params=evidence)).raise_for_status().json()["runs"]
    assert run["input_event"]["payload"]["input"] == payload
    assert run["input_event"]["payload"]["actor_id"] == _REVIEW_ACTOR
    assert run["goal_id"] is None
    if fail:
        assert (original.status_code, original.json()["detail"]) == (502, "local_adapter_failed")
        assert (replay.status_code, replay.json()["detail"]) == (409, "previous_attempt_failed")
        assert settled["status"] == run["status"] == "failed"
    else:
        receipt = replay.raise_for_status().json()
        assert receipt == original.raise_for_status().json()
        assert receipt["run"] == run
        assert receipt["evidence_artifact_id"]
        assert run["status"] == "succeeded"
        assert settled["status"] == "blocked"

    grant, = json.loads(settings.control_plane_operators_json)
    other_token = "synthetic-second-review-operator"
    second_grant = {
        **grant, "actor_id": "second-review-operator",
        "token_sha256": hashlib.sha256(other_token.encode()).hexdigest(),
    }
    monkeypatch.setattr(settings, "control_plane_operators_json", json.dumps([grant, second_grant]))
    for submission, credentials in (
        ({**request, "goal_id": work["goal_id"]}, headers),
        ({**request, "input": {**payload, "work_item": {"owner_agent_id": "another-agent"}}}, headers),
        (request, {**headers, "X-Control-Plane-Operator-Token": other_token}),
    ):
        conflict = await client.post(wake_path, headers=credentials, json=submission)
        assert (conflict.status_code, conflict.json()["detail"]) == (409, "idempotency_key_conflict")

    assert (await client.get("approvals", params=pending)).raise_for_status().json()["approvals"] == []
    assert (await client.get("runs", params=evidence)).raise_for_status().json()["runs"] == [run]
    assert (await client.get(work_path)).raise_for_status().json() == settled
    assert (await client.get("audit-events", params=work_audit)).raise_for_status().json() == audits
    assert len(charges) == 1
    assert (await client.get("budgets/usage")).raise_for_status().json()["usage"] == charges
    assert marker.read_text(encoding="utf-8").splitlines() == ["dispatch"]


@pytest.mark.asyncio
@pytest.mark.parametrize("block", [False, True])
async def test_keyed_manual_wake_pending_retry_preserves_work(
    closed_claim_runner: tuple[AsyncClient, Path], block: bool,
) -> None:
    client, marker = closed_claim_runner
    work = await _work_for_approval(client, "other-owner", "work-owner")
    work_path = f"work-items/{work['work_item_id']}"
    wake_path = "agents/closed-claim-runner/wake"
    headers = {"Idempotency-Key": "pending-wake"}
    body = {"work_item_id": work["work_item_id"]}
    first = await client.post(wake_path, json=body, headers=headers)
    assert (first.status_code, first.json()["detail"]) == (403, "execution_approval_required")
    if block:
        (await client.patch(f"{work_path}/status", json={"status": "blocked"})).raise_for_status()
    before = (await client.get(work_path)).raise_for_status().json()
    assert before["status"] == ("blocked" if block else "awaiting_approval")
    pending, = (await client.get("approvals")).raise_for_status().json()["approvals"]
    assert pending["status"] == "pending"

    retry = await client.post(wake_path, json=body, headers=headers)

    assert (retry.status_code, retry.json()["detail"]) == (403, "execution_approval_required")
    assert (await client.get(work_path)).raise_for_status().json() == before
    assert (await client.get("approvals")).raise_for_status().json()["approvals"] == [pending]
    assert not marker.exists()


@pytest.mark.asyncio
async def test_keyed_manual_wake_replays_unlinked_role_approval(
    closed_claim_runner: tuple[AsyncClient, Path], db_session: AsyncSession,
) -> None:
    client, marker = closed_claim_runner
    agent_path = "agents/closed-claim-runner"
    role = (await client.get(agent_path)).raise_for_status().json()
    role["escalation_policy"] = {"approval_required": True}
    (await client.put(agent_path, json=role)).raise_for_status()
    wake_path = f"{agent_path}/wake"
    headers = {"Idempotency-Key": "unlinked-role-review"}
    request = {"input": {"task": "Check unlinked review"}}

    for _ in range(2):
        denied = await client.post(wake_path, headers=headers, json=request)
        assert (denied.status_code, denied.json()["detail"]) == (403, "execution_approval_required")
    review, = (await client.get("approvals")).raise_for_status().json()["approvals"]
    assert review["status"] == "pending"
    assert review["work_item_id"] is None and review["goal_id"] is None
    assert not marker.exists()
    approved = await client.post(f"approvals/{review['approval_id']}/approve", json={})
    assert approved.raise_for_status().json()["status"] == "approved"

    with pytest.raises(ApprovalRequiredError, match="manual_wakeup_approval_is_scoped"):
        await ApprovalGate(ControlPlaneStores(db_session).approvals).ensure_approved(review["approval_id"])

    original = (await client.post(wake_path, headers=headers, json=request)).raise_for_status().json()
    replay = (await client.post(wake_path, headers=headers, json=request)).raise_for_status().json()
    assert original["run"]["status"] == "succeeded"
    assert replay == original
    assert (await client.get("runs")).raise_for_status().json()["runs"] == [original["run"]]
    assert marker.read_text(encoding="utf-8").splitlines() == ["dispatch"]


@pytest.mark.asyncio
async def test_keyed_manual_wake_preserves_independent_legacy_requests(
    closed_claim_runner: tuple[AsyncClient, Path],
) -> None:
    client, marker = closed_claim_runner
    wake_path = "agents/closed-claim-runner/wake"
    first = (await client.post(wake_path, json={})).raise_for_status().json()["run"]
    second = (await client.post(wake_path, json={})).raise_for_status().json()["run"]
    assert first["status"] == second["status"] == "succeeded"
    assert first["run_id"] != second["run_id"]
    assert marker.read_text(encoding="utf-8").splitlines() == ["dispatch", "dispatch"]


@pytest.mark.asyncio
@pytest.mark.parametrize("approve_first", ["manual_wakeup", "work_item_run"])
async def test_keyed_manual_wake_isolates_work_item_run(
    closed_claim_runner: tuple[AsyncClient, Path], approve_first: str,
) -> None:
    client, marker = closed_claim_runner
    agent_id = "closed-claim-runner"
    work = (await client.post("work-items", json={
        "title": "Review a shared key", "status": "ready",
        "owner_agent_id": agent_id, "approval_required": True,
    })).raise_for_status().json()
    work_item_id = work["work_item_id"]
    work_path = f"work-items/{work_item_id}/run"
    wake_path = f"agents/{agent_id}/wake"
    key = "shared-execution-key"
    work_request = {"json": {"idempotency_key": key}}
    pending = {"status": "pending"}

    denied = await client.post(work_path, **work_request)
    assert (denied.status_code, denied.json()["detail"]) == (403, "execution_approval_required")
    work_review, = (await client.get("approvals", params=pending)).raise_for_status().json()["approvals"]
    wake_request = {
        "headers": {"Idempotency-Key": key},
        "json": {"work_item_id": work_item_id, "input": work_review["metadata"]["reviewed_parameters"]},
    }
    denied = await client.post(wake_path, **wake_request)
    assert (denied.status_code, denied.json()["detail"]) == (403, "execution_approval_required")
    reviews = (await client.get("approvals", params=pending)).raise_for_status().json()["approvals"]
    wake_review, = [review for review in reviews if review["approval_id"] != work_review["approval_id"]]
    executions = {
        "manual_wakeup": (wake_path, wake_request, wake_review["approval_id"]),
        "work_item_run": (work_path, work_request, work_review["approval_id"]),
    }
    first_path, first_request, first_review_id = executions.pop(approve_first)
    (second_trigger, (second_path, second_request, second_review_id)), = executions.items()

    (await client.post(f"approvals/{first_review_id}/approve", json={})).raise_for_status()
    denied = await client.post(second_path, **second_request)
    assert (denied.status_code, denied.json()["detail"]) == (403, "execution_approval_required")
    assert not marker.exists()
    first = (await client.post(first_path, **first_request)).raise_for_status().json()["run"]
    (await client.post(f"approvals/{second_review_id}/approve", json={})).raise_for_status()
    second = (await client.post(second_path, **second_request)).raise_for_status().json()["run"]

    assert first["status"] == second["status"] == "succeeded"
    assert first["input_event"]["payload"]["trigger"] == approve_first
    assert second["input_event"]["payload"]["trigger"] == second_trigger
    assert first["run_id"] != second["run_id"]
    assert marker.read_text(encoding="utf-8").splitlines() == ["dispatch", "dispatch"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reassign_at", ["before_approval", "before_claim"])
async def test_keyed_manual_wake_requires_review_of_current_owners(
    closed_claim_runner: tuple[AsyncClient, Path], db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, reassign_at: str,
) -> None:
    client, marker = closed_claim_runner
    work = await _work_for_approval(client, "other-owner", "work-owner")
    work_item_id = work["work_item_id"]
    wake_path = "agents/closed-claim-runner/wake"
    owners = {"owner_agent_id": "closed-claim-runner", "owner_user_id": "next-owner"}
    request = {
        "headers": {"Idempotency-Key": "owner-review"},
        "json": {"work_item_id": work_item_id, "input": {"work_item": owners}},
    }
    pending = {"status": "pending"}
    first = await client.post(wake_path, **request)
    assert (first.status_code, first.json()["detail"]) == (403, "execution_approval_required")
    old, = (await client.get("approvals", params=pending)).raise_for_status().json()["approvals"]
    approval_path = f"approvals/{old['approval_id']}/approve"

    if reassign_at == "before_approval":
        (await client.post(f"work-items/{work_item_id}/reassign", json=owners)).raise_for_status()
        stale = await client.post(approval_path, json={})
        assert (stale.status_code, stale.json()["detail"]) == (409, "work_item_owner_changed")
    else:
        (await client.post(approval_path, json={})).raise_for_status()
        claim = SqlAlchemyExecutionGovernanceStore.claim

        async def reassign_then_claim(store, *args, **kwargs):
            await db_session.execute(
                update(WorkItemTable).where(WorkItemTable.work_item_id == work_item_id).values(**owners)
            )
            return await claim(store, *args, **kwargs)

        with monkeypatch.context() as claim_window:
            claim_window.setattr(SqlAlchemyExecutionGovernanceStore, "claim", reassign_then_claim)
            stale = await client.post(wake_path, **request)
        assert stale.status_code in {403, 409}, stale.text

    refreshed = await client.post(wake_path, **request)
    assert (refreshed.status_code, refreshed.json()["detail"]) == (403, "execution_approval_required")
    reviews = (await client.get("approvals", params=pending)).raise_for_status().json()["approvals"]
    current, = [review for review in reviews if review["approval_id"] != old["approval_id"]]
    assert current["metadata"]["execution_work_owner"] == owners
    assert not marker.exists()
    assert (await client.get("runs")).raise_for_status().json()["runs"] == []

    (await client.post(f"approvals/{current['approval_id']}/approve", json={})).raise_for_status()
    result = await client.post(wake_path, **request)
    assert result.raise_for_status().json()["run"]["status"] == "succeeded"
    assert marker.read_text(encoding="utf-8").splitlines() == ["dispatch"]


@pytest.mark.asyncio
@pytest.mark.parametrize("approved_before_conflict", [False, True], ids=["pending", "approved"])
async def test_keyed_manual_wake_review_reserves_key_before_dispatch(
    closed_claim_runner: tuple[AsyncClient, Path], approved_before_conflict: bool,
) -> None:
    client, marker = closed_claim_runner
    agent_id = "closed-claim-runner"
    reviewed = await _work_for_approval(client, agent_id, None)
    direct = (await client.post("work-items", json={
        "title": "Direct execution", "status": "ready", "owner_agent_id": agent_id,
    })).raise_for_status().json()
    wake_path = f"agents/{agent_id}/wake"
    headers = {"Idempotency-Key": "reviewed-wake"}
    reviewed_request = {"work_item_id": reviewed["work_item_id"]}
    denied = await client.post(wake_path, headers=headers, json=reviewed_request)
    assert (denied.status_code, denied.json()["detail"]) == (403, "execution_approval_required")
    review, = (await client.get("approvals")).raise_for_status().json()["approvals"]
    approve_path = f"approvals/{review['approval_id']}/approve"
    if approved_before_conflict:
        (await client.post(approve_path, json={})).raise_for_status()
    approvals = (await client.get("approvals")).raise_for_status().json()

    conflict = await client.post(wake_path, headers=headers, json={"work_item_id": direct["work_item_id"]})

    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"] == "idempotency_key_conflict"
    assert (await client.get("approvals")).raise_for_status().json() == approvals
    assert not marker.exists()
    if not approved_before_conflict:
        (await client.post(approve_path, json={})).raise_for_status()
    result = (await client.post(wake_path, headers=headers, json=reviewed_request)).raise_for_status().json()
    replay = (await client.post(wake_path, headers=headers, json=reviewed_request)).raise_for_status().json()
    assert result["run"]["status"] == "succeeded"
    assert replay == result
    assert marker.read_text(encoding="utf-8").splitlines() == ["dispatch"]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["rejected", "expired", "approved_then_expired"])
async def test_keyed_manual_wake_releases_unused_key_after_review_ends(
    closed_claim_runner: tuple[AsyncClient, Path], db_session: AsyncSession, decision: str,
) -> None:
    client, marker = closed_claim_runner
    work = await _work_for_approval(client, "closed-claim-runner", None)
    path = "agents/closed-claim-runner/wake"
    headers = {"Idempotency-Key": "unused-wake"}
    body = {"work_item_id": work["work_item_id"]}
    assert (await client.post(path, headers=headers, json=body)).status_code == 403
    review, = (await client.get("approvals")).raise_for_status().json()["approvals"]
    approval_id = review["approval_id"]
    if decision == "rejected":
        (await client.post(f"approvals/{approval_id}/reject", json={})).raise_for_status()
    else:
        if decision == "approved_then_expired":
            (await client.post(f"approvals/{approval_id}/approve", json={})).raise_for_status()
        row = await db_session.get(ApprovalRequestTable, approval_id)
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db_session.commit()

    direct = (await client.post(path, headers=headers, json={})).raise_for_status().json()
    assert direct["run"]["work_item_id"] is None
    conflict = await client.post(path, headers=headers, json=body)
    assert (conflict.status_code, conflict.json()["detail"]) == (409, "idempotency_key_conflict")
    assert marker.read_text(encoding="utf-8").splitlines() == ["dispatch"]


@pytest.mark.asyncio
async def test_keyed_manual_wake_refuses_unreviewable_owner(
    closed_claim_runner: tuple[AsyncClient, Path],
) -> None:
    client, marker = closed_claim_runner
    work = await _work_for_approval(client, "closed-claim-runner", "password=synthetic-fixture")
    work_id = work["work_item_id"]
    before = (await client.get(f"work-items/{work_id}")).raise_for_status().json()
    response = await client.post(
        "agents/closed-claim-runner/wake",
        headers={"Idempotency-Key": "check-owner"},
        json={"work_item_id": work_id},
    )
    assert (response.status_code, response.json()["detail"]) == (409, "work_item_owner_unreviewable")
    assert (await client.get(f"work-items/{work_id}")).raise_for_status().json() == before
    assert (await client.get("approvals")).raise_for_status().json()["approvals"] == []
    assert not marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("id_field", ["goal_id", "work_item_id"])
@pytest.mark.parametrize("value", ["", " ", " {} "], ids=["empty", "blank", "padded"])
async def test_keyed_manual_wake_rejects_noncanonical_links(
    closed_claim_runner: tuple[AsyncClient, Path], id_field: str, value: str,
) -> None:
    client, marker = closed_claim_runner
    agent_id = "closed-claim-runner"
    work = await _work_for_approval(client, agent_id, None)
    body = {"work_item_id": work["work_item_id"], "goal_id": work["goal_id"]}
    body[id_field] = value.format(work[id_field])

    denied = await client.post(f"agents/{agent_id}/wake", headers={"Idempotency-Key": "invalid-link"}, json=body)

    assert denied.status_code == 422, denied.text
    assert (await client.get("approvals")).raise_for_status().json()["approvals"] == []
    assert (await client.get("runs")).raise_for_status().json()["runs"] == []
    assert not marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", " ", "two words", "a\tb", "k" * 129])
async def test_keyed_manual_wake_rejects_invalid_idempotency_key(
    closed_claim_runner: tuple[AsyncClient, Path], key: str,
) -> None:
    client, marker = closed_claim_runner
    response = await client.post(
        "agents/closed-claim-runner/wake", headers={"Idempotency-Key": key}, json={},
    )
    assert response.status_code == 422
    assert not marker.exists()
    assert (await client.get("runs")).raise_for_status().json()["runs"] == []


@pytest.mark.asyncio
async def test_approval_blocked_matches_owner_before_execution_lock(
    approval_review_client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
):
    client = approval_review_client
    work = await _work_for_approval(client, _HEARTBEAT_REVIEW_AGENT, None)
    work_item_id = work["work_item_id"]
    claim = SqlAlchemyExecutionGovernanceStore.claim

    async def reassign_then_claim(store, *args, **kwargs):
        await db_session.execute(
            update(WorkItemTable).where(WorkItemTable.work_item_id == work_item_id).values(owner_user_id="new-user")
        )
        return await claim(store, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyExecutionGovernanceStore, "claim", reassign_then_claim)
    denied = await client.post(f"work-items/{work_item_id}/run", json={})
    assert denied.status_code == 403
    assert denied.json()["detail"] == "execution_approval_required"
    current = await client.get(f"work-items/{work_item_id}")
    assert current.json()["owner_user_id"] == "new-user"
    listed = await client.get("approvals", params={"status": "pending"})
    review, = listed.json()["approvals"]
    assert review["metadata"]["execution_work_owner"]["owner_user_id"] is None
    metrics = await client.get("operating-metrics")
    assert metrics.json()["work_items"]["approval_blocked"] == 0


async def _approval_audits(client: AsyncClient, approval_id: str) -> list[dict]:
    response = await client.get(
        "audit-events", params={"target_type": "approval", "target_id": approval_id}
    )
    assert response.status_code == 200
    return response.json()["audit_events"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "owner_agent_id", "owner_user_id", "change"),
    [
        ("run", None, "original-user", {"owner_agent_id": "other-owner"}),
        ("retry", "other-owner", None, {"owner_user_id": "next-user"}),
    ],
)
async def test_work_execution_review_rejects_stale_owner(
    approval_review_client: AsyncClient, db_session: AsyncSession,
    endpoint: str, owner_agent_id: str | None, owner_user_id: str | None, change: dict,
) -> None:
    client = approval_review_client
    work = await _work_for_approval(client, owner_agent_id, owner_user_id)
    work_path = f"work-items/{work['work_item_id']}"
    request = {
        "agent_id": _HEARTBEAT_REVIEW_AGENT,
        "input": {f"k{i:03d}": i for i in range(MAX_DETAIL_ITEMS)},
    }
    attempt = await client.post(f"{work_path}/{endpoint}", json=request)
    assert attempt.status_code == 403
    pending = {"status": "pending"}
    review, = (await client.get("approvals", params=pending)).json()["approvals"]
    approval_path = f"approvals/{review['approval_id']}"
    reassigned = await client.post(f"{work_path}/reassign", json=change)
    assert reassigned.status_code == 200
    before_decision = await client.get(work_path)
    assert before_decision.status_code == 200

    decision = await client.post(f"{approval_path}/approve", json={})
    assert decision.status_code == 409, decision.text
    assert decision.json()["detail"] == "work_item_owner_changed"
    assert decision.headers[ERROR_CODE_HEADER] == "control_plane.work_item_owner_changed"
    assert review["metadata"]["execution_namespace"] == "work_item_run"
    assert "work_item" not in review["metadata"]["reviewed_parameters"]
    assert (await client.get("approvals", params=pending)).json()["approvals"] == [review]
    assert (await client.get(work_path)).json() == before_decision.json()
    assert await db_session.scalar(select(AgentRunTable.run_id)) is None
    assert await db_session.scalar(select(ExecutionLeaseTable.execution_id)) is None
    assert await db_session.scalar(select(ExecutionReservationTable.execution_id)) is None
    assert await db_session.scalar(select(BudgetUsageTable.usage_id)) is None
    audit, = await _approval_audits(client, review["approval_id"])
    assert audit["action"] == "approval.review_denied"
    assert audit["actor_id"] == _REVIEW_ACTOR
    assert audit["detail"] == {"reason": "work_item_owner_changed"}

    fresh_attempt = await client.post(f"{work_path}/{endpoint}", json=request)
    assert fresh_attempt.status_code == 403
    reviews = (await client.get("approvals", params=pending)).json()["approvals"]
    assert review in reviews
    fresh, = [item for item in reviews if item["approval_id"] != review["approval_id"]]
    assert fresh["metadata"]["execution_work_owner"] == {
        field: reassigned.json()[field] for field in ("owner_agent_id", "owner_user_id")
    }
    accepted = await client.post(f"approvals/{fresh['approval_id']}/approve", json={})
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "approved"
    rejected = await client.post(f"{approval_path}/reject", json={})
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["legacy", "partial", "redacted", "manual-linked", "manual-unscoped"])
async def test_owner_handoff_preserves_other_execution_review_decisions(
    approval_review_client: AsyncClient, db_session: AsyncSession, source: str,
) -> None:
    client = approval_review_client
    owner_user_id = "original password=synthetic-fixture" if source == "redacted" else "original-user"
    work = await _work_for_approval(client, "other-owner", owner_user_id)
    work_path = f"work-items/{work['work_item_id']}"
    if source.startswith("manual"):
        linked = source == "manual-linked"
        executor = _HEARTBEAT_REVIEW_AGENT
        if not linked:
            executor = "unscoped-reviewer"
            created = await client.post("agents", json={**_HEARTBEAT_REVIEW_ROLE, "agent_id": executor})
            assert created.status_code == 201
        attempted = await client.post(f"agents/{executor}/wake", json={
            "work_item_id": work["work_item_id"] if linked else None,
            "goal_id": work["goal_id"] if linked else None,
            "trigger": "work_item_run",
            "input": {"work_item": {"owner_agent_id": "other-owner", "owner_user_id": owner_user_id}},
        })
    else:
        attempted = await client.post(f"{work_path}/run", json={"agent_id": _HEARTBEAT_REVIEW_AGENT})
    assert attempted.status_code == 403
    assert attempted.json()["detail"] == "execution_approval_required"
    review, = (await client.get("approvals", params={"status": "pending"})).json()["approvals"]
    if source.startswith("manual"):
        assert review["metadata"].get("execution_namespace") != "work_item_run"
    if source == "redacted":
        assert owner_user_id not in json.dumps(review["metadata"])
    if source in {"legacy", "partial"}:
        row = await db_session.get(ApprovalRequestTable, review["approval_id"])
        metadata = dict(row.metadata_json)
        if source == "legacy":
            metadata.pop("execution_namespace", None)
        else:
            metadata["execution_work_owner"] = {"owner_agent_id": "other-owner"}
        row.metadata_json = metadata
        await db_session.commit()
    changed = await client.post(f"{work_path}/reassign", json={"owner_user_id": "next-user"})
    assert changed.status_code == 200
    accepted = await client.post(f"approvals/{review['approval_id']}/approve", json={})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "approved"


async def _set_heartbeat_review_metadata(
    db_session: AsyncSession, approval_id: str, **overrides: object,
) -> None:
    row = await db_session.get(ApprovalRequestTable, approval_id)
    assert row is not None
    row.metadata_json = {
        **row.metadata_json,
        "heartbeat_review_version": 1,
        "reviewed_action": "wakeup",
        **overrides,
    }
    await db_session.commit()


_PROPOSAL_REVIEW = {
    "tier": EvolutionTier.L2,
    "scope": "agent-routing",
    "expected_benefit": "Reduce routing latency.",
    "risk": "Routing behavior may regress.",
}


async def _proposal_audits(client: AsyncClient) -> list[dict]:
    response = await client.get("audit-events", params={"target_type": "evolution_proposal"})
    assert response.status_code == 200
    return response.json()["audit_events"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "status"])
async def test_evolution_proposal_rejects_scheduled_approval_link(
    scheduled_http_review: tuple[AsyncClient, dict], db_session: AsyncSession, operation: str,
):
    client, review = scheduled_http_review
    approval_id = review["approval_id"]
    row = await db_session.get(ApprovalRequestTable, approval_id)
    assert row is not None
    marker = "execution_namespace" if operation == "create" else "heartbeat_review_version"
    row.metadata_json = {marker: review["metadata"][marker]}
    await db_session.commit()

    if operation == "status":
        created = await client.post("evolution-proposals", json=_PROPOSAL_REVIEW)
        assert created.status_code == 201
    before = (await client.get("evolution-proposals")).json()
    audits = await _proposal_audits(client)

    if operation == "create":
        response = await client.post(
            "evolution-proposals", json={**_PROPOSAL_REVIEW, "approval_id": approval_id},
        )
    else:
        response = await client.patch(
            f"evolution-proposals/{created.json()['proposal_id']}/status",
            json={"approval_id": approval_id},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "approval_not_found"
    assert response.headers[ERROR_CODE_HEADER] == "control_plane.approval_not_found"
    assert (await client.get("evolution-proposals")).json() == before
    assert await _proposal_audits(client) == audits


@pytest.mark.asyncio
async def test_agent_record_rejects_scheduled_evolution_proposal_approval(
    scheduled_http_review: tuple[AsyncClient, dict], db_session: AsyncSession,
):
    client, review = scheduled_http_review

    with pytest.raises(EvolutionProposalApprovalNotFoundError):
        await record_evolution_proposal_with_audit(
            ControlPlaneStores(db_session).evolution_proposals,
            company_id=_REVIEW_COMPANY,
            **_PROPOSAL_REVIEW,
            evidence={},
            approval_state="pending",
            approval_id=review["approval_id"],
            metadata={},
            actor_id="evolution-module",
            trace_id=None,
        )

    assert (await client.get("evolution-proposals")).json()["total"] == 0
    assert await _proposal_audits(client) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["approve", "reject"])
@pytest.mark.parametrize("channel", ["operator", "event"])
async def test_scheduled_approval_decision_preserves_linked_evolution_proposal(
    scheduled_http_review: tuple[AsyncClient, dict],
    db_session: AsyncSession,
    direction: str,
    channel: str,
):
    client, review = scheduled_http_review
    approval_id = review["approval_id"]
    stores = ControlPlaneStores(db_session)
    store = stores.evolution_proposals
    proposal = await store.create_evolution_proposal(EvolutionProposal(
        company_id=_REVIEW_COMPANY, approval_id=approval_id, **_PROPOSAL_REVIEW,
    ))
    await db_session.commit()
    uri = f"evolution-proposals/{proposal.proposal_id}"
    before = (await client.get(uri)).json()

    if channel == "operator":
        response = await client.post(f"approvals/{approval_id}/{direction}", json={
            "reviewed_intent_hash": review["metadata"]["execution_intent_hash"],
        })
        assert response.status_code == 200
        assert response.json()["approved"] == (direction == "approve")
    else:
        decision = await resolve_approval(
            stores.approvals,
            approval_id=approval_id,
            resolved_by=_REVIEW_ACTOR,
            approved=direction == "approve",
            reviewed_intent_hash=review["metadata"]["execution_intent_hash"],
        )
        assert decision.approved == (direction == "approve")
        event_type = (
            EventTypes.APPROVAL_GRANTED if direction == "approve" else EventTypes.APPROVAL_REJECTED
        )
        event, = [
            event for event in await stores.event_outbox.list_pending()
            if event.event_type == event_type and event.payload["target_id"] == approval_id
        ]
        await apply_approval_resolution_event_to_linked_proposal(
            store, event_from_outbox_row(event)
        )

    assert (await client.get(uri)).json() == before
    assert await _proposal_audits(client) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "target", "replacement", "error"),
    [
        ("proposed", "canary", False, "approval_required"),
        ("canary", "active", False, "approval_required"),
        (None, None, False, "approval_required"),
        ("proposed", "rejected", False, None),
        ("canary", "rolled_back", False, None),
        ("proposed", "canary", True, None),
    ],
)
async def test_evolution_rollout_with_persisted_scheduled_approval(
    scheduled_http_review: tuple[AsyncClient, dict],
    db_session: AsyncSession,
    current: str | None,
    target: str | None,
    replacement: bool,
    error: str | None,
):
    client, review = scheduled_http_review
    approval_id = review["approval_id"]
    approved = await client.post(f"approvals/{approval_id}/approve", json={
        "reviewed_intent_hash": review["metadata"]["execution_intent_hash"],
    })
    assert approved.status_code == 200
    assert approved.json()["approved"] is True

    stores = ControlPlaneStores(db_session)
    proposal = await stores.evolution_proposals.create_evolution_proposal(EvolutionProposal(
        company_id=_REVIEW_COMPANY,
        approval_id=approval_id,
        approval_state="approved",
        **({} if current is None else {"rollout_state": current}),
        **_PROPOSAL_REVIEW,
    ))
    await db_session.commit()
    uri = f"evolution-proposals/{proposal.proposal_id}"
    before = (await client.get(uri)).json()

    body = {"approval_state": "approved"} if target is None else {"rollout_state": target}
    if replacement:
        generic = await ApprovalGate(stores.approvals).request_approval(
            company_id=_REVIEW_COMPANY,
            category=ApprovalCategory.TECHNICAL,
            requested_by="agent:evolution-module",
            source_agent_id="evolution-module",
            proposed_action="Review routing proposal.",
            reason="Reduce routing latency.",
            risk="Routing behavior may regress.",
            rollback_note="Keep current routing.",
            affected_resources=["agent-routing"],
        )
        resolved = await client.post(f"approvals/{generic.approval_id}/approve", json={})
        assert resolved.status_code == 200
        body["approval_id"] = generic.approval_id

    response = await client.patch(f"{uri}/status", json=body)

    if error is not None:
        assert response.status_code == 400
        assert response.json()["detail"] == error
        assert (await client.get(uri)).json() == before
        assert await _proposal_audits(client) == []
    else:
        assert response.status_code == 200
        saved = (await client.get(uri)).json()
        assert saved["rollout_state"] == target
        assert saved["approval_id"] == body.get("approval_id", approval_id)


@pytest.mark.asyncio
async def test_operator_confirms_scheduled_http_wakeup_approval(
    scheduled_http_review: tuple[AsyncClient, dict], db_session: AsyncSession,
):
    client, review = scheduled_http_review
    approval_id = review["approval_id"]
    metadata = review["metadata"]
    digest = metadata["execution_intent_hash"]
    assert len(digest) == 64 and set(digest) <= set("0123456789abcdef")
    assert review["company_id"] == _REVIEW_COMPANY
    assert review["source_agent_id"] == _HEARTBEAT_REVIEW_AGENT
    decision = {"reviewed_intent_hash": digest, "resolved_by": "other-actor"}
    approved = await client.post(f"approvals/{approval_id}/approve", json=decision)
    assert approved.status_code == 200
    assert approved.json() == {"approval_id": approval_id, "status": "approved", "approved": True}
    persisted, = (await client.get("approvals")).json()["approvals"]
    assert persisted["resolved_by"] == _REVIEW_ACTOR
    assert persisted["metadata"]["reviewed_intent_hash"] == digest
    assert metadata == {
        "heartbeat_review_version": 1,
        "reviewed_action": "wakeup",
        "reviewed_adapter_type": "http",
        "execution_namespace": "scheduled_heartbeat",
        "execution_intent_hash": digest,
        "execution_key": metadata["execution_key"],
        "reviewed_parameters": metadata["reviewed_parameters"],
        "cost_ceiling_usd": "0.125000",
    }
    slot = metadata["reviewed_parameters"]
    assert slot["heartbeat_interval_seconds"] == 300
    assert canonical_heartbeat_slot(_HEARTBEAT_REVIEW_AGENT, slot) == (metadata["execution_key"], slot)

    replay = await client.post(f"approvals/{approval_id}/approve", json=decision)
    assert replay.status_code == 400
    assert replay.json()["detail"] == "invalid_approval_transition"
    audit, = await _approval_audits(client, approval_id)
    assert audit["action"] == EventTypes.APPROVAL_GRANTED
    assert audit["actor_id"] == _REVIEW_ACTOR
    assert audit["detail"]["reviewed_intent_hash"] == digest

    with pytest.raises(ApprovalRequiredError):
        await ApprovalGate(ControlPlaneStores(db_session).approvals).ensure_approved(approval_id)


def test_approval_openapi_documents_review_conflict_details() -> None:
    app = FastAPI()
    app.include_router(create_control_plane_router())
    operation = app.openapi()["paths"]["/api/v1/control-plane/approvals/{approval_id}/approve"]["post"]
    description = operation["responses"]["409"]["description"]
    assert "heartbeat_review_mismatch" in description
    assert "native_wbs_review_mismatch" in description
    assert "work_item_owner_changed" in description


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["missing", "empty", "wrong", "prior", "version", "slot", "incomplete", "custom"],
)
async def test_scheduled_http_wakeup_approval_denies_invalid_confirmation(
    scheduled_http_review: tuple[AsyncClient, dict], db_session: AsyncSession, case: str,
):
    client, review = scheduled_http_review
    metadata = review["metadata"]
    digest = metadata["execution_intent_hash"]
    if case == "prior":
        revised = {**_HEARTBEAT_REVIEW_ROLE, "adapter_config": {
            **_HEARTBEAT_REVIEW_ROLE["adapter_config"], "path": "/revised-request",
        }}
        updated = await client.put(f"agents/{_HEARTBEAT_REVIEW_AGENT}", json=revised)
        assert updated.status_code == 200
        review = await _request_heartbeat_review(client)
        assert review["metadata"]["execution_intent_hash"] != digest
    approval_id = review["approval_id"]
    overrides = {
        "version": {"heartbeat_review_version": 2},
        "slot": {"execution_key": metadata["execution_key"] + "-invalid"},
        "incomplete": {"reviewed_action": None},
        "custom": {"heartbeat_custom_action": True},
    }
    await _set_heartbeat_review_metadata(db_session, approval_id, **overrides.get(case, {}))
    body = {"resolved_by": "other-actor"}
    if case != "missing":
        body["reviewed_intent_hash"] = {"empty": "", "wrong": "f" * 64}.get(case, digest)
    denied = await client.post(f"approvals/{approval_id}/approve", json=body)
    assert denied.status_code == 409
    assert denied.json()["detail"] == "heartbeat_review_mismatch"
    pending, = (await client.get("approvals", params={"status": "pending"})).json()["approvals"]
    assert pending["approval_id"] == approval_id
    assert pending["resolved_by"] is None
    assert "reviewed_intent_hash" not in pending["metadata"]
    audit, = await _approval_audits(client, approval_id)
    assert audit["action"] == "approval.review_denied"
    assert audit["actor_id"] == _REVIEW_ACTOR
    assert audit["detail"] == {"reason": "heartbeat_review_mismatch"}

    rejected = await client.post(f"approvals/{approval_id}/reject", json={})
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    runs = await client.get("runs", params={"agent_id": _HEARTBEAT_REVIEW_AGENT})
    assert runs.json()["runs"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [False, True])
async def test_legacy_scheduled_http_wakeup_requires_a_new_review(
    scheduled_http_review: tuple[AsyncClient, dict], db_session: AsyncSession, confirm: bool,
) -> None:
    client, review = scheduled_http_review
    approval_id = review["approval_id"]
    row = await db_session.get(ApprovalRequestTable, approval_id)
    assert row is not None
    legacy_metadata = dict(review["metadata"])
    del legacy_metadata["heartbeat_review_version"], legacy_metadata["reviewed_action"]
    row.metadata_json = legacy_metadata
    await db_session.commit()

    uri = f"approvals/{approval_id}/approve"
    body = {"reviewed_intent_hash": legacy_metadata["execution_intent_hash"]} if confirm else {}
    denied = await client.post(uri, json=body)
    assert denied.status_code == 409
    assert denied.json()["detail"] == "heartbeat_review_mismatch"
    pending, = (await client.get("approvals", params={"status": "pending"})).json()["approvals"]
    assert pending == {**review, "metadata": legacy_metadata}
    audit, = await _approval_audits(client, approval_id)
    assert audit["action"] == "approval.review_denied"
    assert audit["actor_id"] == _REVIEW_ACTOR
    assert audit["detail"] == {"reason": "heartbeat_review_mismatch"}
    outbox = ControlPlaneStores(db_session).event_outbox
    assert all(
        event.event_type != EventTypes.APPROVAL_GRANTED for event in await outbox.list_pending()
    )

    replacement = await _request_heartbeat_review(client)
    replacement_id = replacement["approval_id"]
    assert replacement_id != approval_id
    assert replacement["requested_by"] == review["requested_by"]
    metadata = replacement["metadata"]
    assert metadata["heartbeat_review_version"] == 1
    assert metadata["reviewed_action"] == "wakeup"
    assert "reviewed_intent_hash" not in metadata

    replay = await client.post(uri, json=body)
    assert replay.status_code == 400
    assert replay.json()["detail"] == "invalid_approval_transition"
    approvals = (await client.get("approvals")).json()["approvals"]
    assert {item["approval_id"]: item["status"] for item in approvals} == {
        approval_id: "cancelled", replacement_id: "pending",
    }
    runs = await client.get("runs", params={"agent_id": _HEARTBEAT_REVIEW_AGENT})
    assert runs.json()["runs"] == []


@pytest.mark.asyncio
async def test_scheduled_http_wakeup_approval_preserves_expiry(
    scheduled_http_review: tuple[AsyncClient, dict], db_session: AsyncSession,
):
    client, review = scheduled_http_review
    approval_id = review["approval_id"]
    row = await db_session.get(ApprovalRequestTable, approval_id)
    assert row is not None
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await _set_heartbeat_review_metadata(db_session, approval_id)
    expired = await client.post(
        f"approvals/{approval_id}/approve",
        json={"reviewed_intent_hash": review["metadata"]["execution_intent_hash"]},
    )
    assert expired.status_code == 404
    assert expired.json()["detail"] == "approval_expired"
    pending, = (await client.get("approvals", params={"status": "pending"})).json()["approvals"]
    assert pending["approval_id"] == approval_id
    assert not await _approval_audits(client, approval_id)
    rejected = await client.post(f"approvals/{approval_id}/reject", json={})
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"


@pytest.mark.asyncio
async def test_development_board_cannot_confirm_scheduled_http_wakeup_approval(
    scheduled_http_review: tuple[AsyncClient, dict], db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    client, review = scheduled_http_review
    approval_id = review["approval_id"]
    await _set_heartbeat_review_metadata(db_session, approval_id)
    monkeypatch.setattr(settings, "control_plane_operators_json", "")
    monkeypatch.setattr(settings, "app_env", "test")
    denied = await client.post(
        f"approvals/{approval_id}/approve",
        json={"reviewed_intent_hash": review["metadata"]["execution_intent_hash"]},
    )
    assert 400 <= denied.status_code < 500
    pending, = (await client.get("approvals", params={"status": "pending"})).json()["approvals"]
    assert pending["approval_id"] == approval_id


@pytest.mark.asyncio
async def test_status_only_approval_gate_cannot_resolve_scheduled_http_wakeup(
    scheduled_http_review: tuple[AsyncClient, dict], db_session: AsyncSession,
):
    client, review = scheduled_http_review
    approval_id = review["approval_id"]
    await _set_heartbeat_review_metadata(db_session, approval_id)
    gate = ApprovalGate(ControlPlaneStores(db_session).approvals)
    with pytest.raises(ApprovalRequiredError):
        await gate.approve(approval_id, resolved_by=_REVIEW_ACTOR)
    pending, = (await client.get("approvals", params={"status": "pending"})).json()["approvals"]
    assert pending["approval_id"] == approval_id


_WBS_INTENT_HASH = "a" * 64
_WBS_STORY_SUBJECT = "Private draft for the export workflow"
_WBS_SUBMITTED_VALUE = "private-submitted-approval-value"


@pytest_asyncio.fixture
async def native_wbs_review(
    approval_review_client: AsyncClient, db_session: AsyncSession,
) -> tuple[AsyncClient, ApprovalRequest]:
    stores = ControlPlaneStores(db_session)
    goal = await stores.goals.create_goal(Goal(company_id=_REVIEW_COMPANY, title="Export goal"))
    work_item = await stores.work_items.create_work_item(WorkItem(
        company_id=_REVIEW_COMPANY, goal_id=goal.goal_id, title="Export workflow",
    ))
    requirement_manager = AgentRole(
        company_id=_REVIEW_COMPANY, agent_id="requirement-manager",
        display_name="Requirement Manager", adapter_type="http",
    )
    lineage = {
        "goal_id": goal.goal_id,
        "work_item_id": work_item.work_item_id,
        "trace_id": "trace-wbs-intake",
    }
    intake = await start_agent_wakeup_run(
        stores.agent_operations, requirement_manager, input_payload={"action": "ingest"},
        actor_id=_REVIEW_ACTOR, trigger="work_item_run", **lineage,
    )
    run_id = intake.run.run_id
    intake_hash = "b" * 64
    await complete_agent_wakeup_run(
        stores.agent_operations, requirement_manager, run_id=run_id, input_event=intake.input_event,
        output={
            "status": "recorded",
            "adapter": "http",
            "native_request_hash": intake_hash,
            "response": {"executor_receipt": {
                **lineage,
                "company_id": _REVIEW_COMPANY,
                "run_id": run_id,
                "agent_id": requirement_manager.agent_id,
                "runtime_id": requirement_manager.agent_id,
                "request_hash": intake_hash,
            }},
        },
        actor_id=_REVIEW_ACTOR, trigger="work_item_run", **lineage,
    )
    run = await stores.agent_runs.get_agent_run(run_id)
    assert run is not None
    verified = verify_intake(
        run, company_id=_REVIEW_COMPANY, goal_id=goal.goal_id, work_item_id=work_item.work_item_id,
    )
    assert verified["trace_id"] == lineage["trace_id"]
    review = await stores.approvals.request_approval(ApprovalRequest(
        company_id=_REVIEW_COMPANY,
        category=ApprovalCategory.CUSTOMER,
        requested_by="agent:pjm-agent",
        source_agent_id="pjm-agent",
        proposed_action="Write approved decomposition for OP WP#902",
        reason="Review the export changes.",
        risk="Creates work packages.",
        rollback_note="Remove the created work packages.",
        affected_resources=[
            "openproject:project:71", "openproject:wp:902", f"pjm:wbs:sha256:{_WBS_INTENT_HASH}",
        ],
        run_id=run_id,
        **lineage,
        metadata={"native_wbs_review": {
            "version": 1,
            "project_id": 71,
            "parent_wp_id": 902,
            "intent_hash": _WBS_INTENT_HASH,
            "stories": [
                {"subject": _WBS_STORY_SUBJECT, "estimated_hours": 8, "tasks": [
                    {"subject": "Write export adapter", "estimated_hours": 3},
                    {"subject": "Connect export status", "estimated_hours": 1},
                ]},
                {"subject": "Check export results", "estimated_hours": 16, "tasks": [
                    {"subject": "Verify exported rows", "estimated_hours": 4},
                ]},
            ],
        }},
    ))
    await db_session.commit()
    return approval_review_client, review


@pytest.mark.asyncio
async def test_operator_confirms_native_wbs_review(
    native_wbs_review: tuple[AsyncClient, ApprovalRequest],
    monkeypatch: pytest.MonkeyPatch,
):
    client, review = native_wbs_review
    uri = f"approvals/{review.approval_id}/approve"
    company = {"company_id": review.company_id}
    confirmation = {"reviewed_intent_hash": _WBS_INTENT_HASH, "resolved_by": _WBS_SUBMITTED_VALUE}
    grants = json.loads(settings.control_plane_operators_json)
    grants[0]["scopes"] = ["control-plane:read"]
    with monkeypatch.context() as reader:
        reader.setattr(settings, "control_plane_operators_json", json.dumps(grants))
        listed = await client.get("approvals", params={"status": "pending"})
        assert listed.status_code == 200
        visible, = listed.json()["approvals"]
        assert visible["metadata"] == review.metadata
        assert visible["affected_resources"] == review.affected_resources
        forbidden = await client.post(uri, json=confirmation)
        assert forbidden.status_code == 403
        assert forbidden.json()["detail"] == "operator_scope_denied"
        metrics = await client.get("operating-metrics", params=company)
        assert metrics.status_code == 200
        assert metrics.json()["work_items"]["approval_blocked"] == 1

    approved = await client.post(uri, json=confirmation)
    assert approved.status_code == 200
    assert approved.json() == {"approval_id": review.approval_id, "status": "approved", "approved": True}
    metrics = await client.get("operating-metrics", params=company)
    assert metrics.status_code == 200
    assert metrics.json()["work_items"]["approval_blocked"] == 0

    duplicate = await client.post(uri, json=confirmation)
    assert duplicate.status_code == 400
    assert duplicate.json()["detail"] == "invalid_approval_transition"
    rejected = await client.post(f"approvals/{review.approval_id}/reject", json={})
    assert rejected.status_code == 400
    assert rejected.json()["detail"] == "invalid_approval_transition"

    saved, = (await client.get("approvals", params={"status": "approved"})).json()["approvals"]
    assert saved["resolved_by"] == _REVIEW_ACTOR
    assert saved["metadata"] == {**review.metadata, "reviewed_intent_hash": _WBS_INTENT_HASH}
    audit, = await _approval_audits(client, review.approval_id)
    assert audit["action"] == EventTypes.APPROVAL_GRANTED
    assert audit["actor_id"] == _REVIEW_ACTOR
    assert audit["detail"]["reviewed_intent_hash"] == _WBS_INTENT_HASH
    assert "native_wbs_review" not in audit["detail"]
    assert _WBS_STORY_SUBJECT not in json.dumps(audit)
    assert _WBS_SUBMITTED_VALUE not in json.dumps(audit)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "bare", "wrong_digest", "missing_snapshot", "unsupported", "mixed", "malformed",
    "tampered_project", "tampered_resources", "wrong_requester", "wrong_source",
    "wrong_category", "wrong_action", "padded_action", "missing_lineage", "consumed", "fallback", "expired",
    "wrong_run_owner", "failed_intake", "missing_receipt", "nonobject_receipt", "wrong_trace", "wrong_work_item",
    "invalid_ingest_input", "invalid_intake_payload", "invalid_intake_result", "invalid_intake_response",
    "other_request_hash",
])
async def test_native_wbs_review_denies_invalid_confirmation(
    native_wbs_review: tuple[AsyncClient, ApprovalRequest], db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, case: str,
):
    client, review = native_wbs_review
    approval_id = review.approval_id
    row = await db_session.get(ApprovalRequestTable, approval_id)
    assert row is not None
    base_snapshot = review.metadata["native_wbs_review"]
    first_story, *remaining_stories = base_snapshot["stories"]
    snapshot = {
        **base_snapshot,
        **{
            "unsupported": {"version": 2},
            "malformed": {"stories": [{**first_story, "estimated_hours": 8.0}, *remaining_stories]},
            "tampered_project": {"project_id": 72},
        }.get(case, {}),
    }
    row.metadata_json = {"native_wbs_review": None if case == "missing_snapshot" else snapshot}
    row.metadata_json = {**row.metadata_json, **{
        "mixed": {"heartbeat_review_version": 1},
        "consumed": {"consumed_execution_id": "exec_prior_review"},
    }.get(case, {})}
    if case == "malformed":
        # Python considers 8.0 equal to 8. Persist the changed JSON type.
        flag_modified(row, "metadata_json")
    for key, value in {
        "tampered_resources": {"affected_resources": list(reversed(row.affected_resources))},
        "wrong_requester": {"requested_by": "agent:dev-agent"},
        "wrong_source": {"source_agent_id": "dev-agent"},
        "wrong_category": {"category": "technical"},
        "wrong_action": {"proposed_action": "Update work package"},
        "padded_action": {"proposed_action": f"{review.proposed_action} "},
        "missing_lineage": {"run_id": None},
        "wrong_trace": {"trace_id": "trace-other-intake"},
        "expired": {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
    }.get(case, {}).items():
        setattr(row, key, value)
    if case in (
        "wrong_run_owner", "failed_intake", "missing_receipt", "nonobject_receipt", "other_request_hash",
        "invalid_ingest_input", "invalid_intake_payload", "invalid_intake_result", "invalid_intake_response",
    ):
        run = await db_session.get(AgentRunTable, review.run_id)
        assert run is not None
        if case == "wrong_run_owner":
            run.agent_id = "pjm-agent"
        elif case == "failed_intake":
            await db_session.execute(
                update(AgentRunTable)
                .where(AgentRunTable.run_id == run.run_id)
                .values(status=AgentRunStatus.FAILED.value)
                .execution_options(synchronize_session=False)
            )
            assert run.status == AgentRunStatus.SUCCEEDED.value
        elif case == "invalid_ingest_input":
            run.input_event["payload"]["input"] = None
            flag_modified(run, "input_event")
        else:
            event = run.output_events[-1]
            response = event["payload"]["output"]["response"]
            if case == "invalid_intake_payload":
                event["payload"] = []
            elif case == "invalid_intake_result":
                event["payload"]["output"] = None
            elif case == "invalid_intake_response":
                event["payload"]["output"]["response"] = False
            elif case == "other_request_hash":
                response["executor_receipt"]["request_hash"] = "e" * 64
            elif case == "missing_receipt":
                del response["executor_receipt"]
            else:
                response["executor_receipt"] = "invalid-receipt"
            flag_modified(run, "output_events")
    if case == "wrong_work_item":
        other_work_item = await ControlPlaneStores(db_session).work_items.create_work_item(WorkItem(
            company_id=review.company_id, goal_id=review.goal_id, title="Other export workflow",
        ))
        row.work_item_id = other_work_item.work_item_id
    await db_session.commit()
    if case == "malformed":
        await db_session.refresh(row, ["metadata_json"])
        stored = row.metadata_json["native_wbs_review"]["stories"][0]
        assert type(stored["estimated_hours"]) is float

    if case == "fallback":
        monkeypatch.setattr(settings, "control_plane_operators_json", "")
        monkeypatch.setattr(settings, "app_env", "test")
    submitted_digest = "f" * 64 if case == "wrong_digest" else _WBS_INTENT_HASH
    body = {} if case == "bare" else {
        "resolved_by": _WBS_SUBMITTED_VALUE, "reviewed_intent_hash": submitted_digest,
    }
    denied = await client.post(f"approvals/{approval_id}/approve", json=body)
    assert denied.status_code == 409
    assert denied.json()["detail"] == "native_wbs_review_mismatch"
    assert _WBS_STORY_SUBJECT not in denied.text
    assert _WBS_SUBMITTED_VALUE not in denied.text
    assert submitted_digest not in denied.text
    pending, = (await client.get("approvals", params={"status": "pending"})).json()["approvals"]
    assert pending["approval_id"] == approval_id
    assert pending["resolved_by"] is None
    assert pending["resolved_at"] is None
    assert "reviewed_intent_hash" not in pending["metadata"]
    audit, = await _approval_audits(client, approval_id)
    assert audit["action"] == "approval.review_denied"
    assert audit["actor_id"] == ("development:board" if case == "fallback" else _REVIEW_ACTOR)
    assert audit["detail"] == {"reason": "native_wbs_review_mismatch"}
    assert _WBS_SUBMITTED_VALUE not in json.dumps(audit)
    assert _WBS_STORY_SUBJECT not in json.dumps(audit)
    if case in {
        "missing_lineage", "wrong_trace", "wrong_work_item", "wrong_run_owner", "failed_intake",
        "consumed", "mixed", "missing_snapshot", "wrong_source", "wrong_requester", "wrong_category", "expired",
    }:
        metrics = await client.get("operating-metrics", params={"company_id": review.company_id})
        assert metrics.status_code == 200
        assert metrics.json()["work_items"]["approval_blocked"] == 0
    if case == "expired":
        rejected = await client.post(f"approvals/{approval_id}/reject", json={})
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "rejected"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "metadata", "status"),
    [
        pytest.param("approve", {}, "approved", id="legacy"),
        pytest.param("reject", {"native_wbs_review": None}, "rejected", id="invalid-review"),
    ],
)
async def test_wbs_approval_preserves_status_only_resolution(
    native_wbs_review: tuple[AsyncClient, ApprovalRequest], db_session: AsyncSession,
    decision: str, metadata: dict, status: str,
):
    client, review = native_wbs_review
    row = await db_session.get(ApprovalRequestTable, review.approval_id)
    assert row is not None
    row.metadata_json = metadata
    await db_session.commit()
    response = await client.post(f"approvals/{review.approval_id}/{decision}", json={})
    assert response.status_code == 200
    assert response.json() == {
        "approval_id": review.approval_id, "status": status, "approved": status == "approved",
    }
    saved, = (await client.get("approvals", params={"status": status})).json()["approvals"]
    assert saved["metadata"] == metadata


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["generic_gate", "evolution_create", "evolution_status"])
async def test_native_wbs_decision_is_scoped_to_delivery(
    native_wbs_review: tuple[AsyncClient, ApprovalRequest], db_session: AsyncSession, consumer: str,
):
    client, review = native_wbs_review
    approval_id = review.approval_id
    approved = await client.post(f"approvals/{approval_id}/approve", json={
        "reviewed_intent_hash": _WBS_INTENT_HASH,
    })
    assert approved.status_code == 200
    assert approved.json()["approved"] is True

    if consumer == "generic_gate":
        with pytest.raises(ApprovalRequiredError):
            await ApprovalGate(ControlPlaneStores(db_session).approvals).ensure_approved(approval_id)
        return
    if consumer == "evolution_status":
        created = await client.post("evolution-proposals", json=_PROPOSAL_REVIEW)
        assert created.status_code == 201
    before = (await client.get("evolution-proposals")).json()
    audits = await _proposal_audits(client)
    if consumer == "evolution_status":
        response = await client.patch(
            f"evolution-proposals/{created.json()['proposal_id']}/status",
            json={"approval_id": approval_id},
        )
    else:
        response = await client.post(
            "evolution-proposals", json={**_PROPOSAL_REVIEW, "approval_id": approval_id},
        )
    assert response.status_code == 400
    assert response.json()["detail"] == "approval_not_found"
    assert (await client.get("evolution-proposals")).json() == before
    assert await _proposal_audits(client) == audits


@pytest.mark.asyncio
async def test_control_plane_heartbeat_scheduler_skips_agents_without_opt_in(
    db_session: AsyncSession,
):
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(
        CompanyContext(company_id="cmp_no_heartbeat", name="No Heartbeat Test")
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_no_heartbeat",
                "agent_id": "manual-only",
                "display_name": "Manual Only",
                "adapter_type": "builtin",
            },
        )
        scheduled = await client.post(
            "/api/v1/control-plane/scheduler/heartbeats/run-once",
            json={"company_id": "cmp_no_heartbeat"},
        )
        runs = await client.get(
            "/api/v1/control-plane/runs",
            params={"company_id": "cmp_no_heartbeat", "agent_id": "manual-only"},
        )

    assert scheduled.status_code == 200
    assert scheduled.json()["total"] == 0
    assert scheduled.json()["results"] == []
    assert runs.json()["runs"] == []


@pytest.mark.asyncio
async def test_heartbeat_pages_scan_enabled_roles_and_preserve_latest_run_policy(
    db_session: AsyncSession,
):
    stores = ControlPlaneStores(db_session)
    company_id, foreign_id = "cmp_page", "cmp_other_page"
    for company in (company_id, foreign_id):
        await stores.companies.create_company(CompanyContext(company_id=company, name=company))
    for agent_id, enabled, interval, status in (
        ("report-a", True, {"malformed": True}, "active"),
        ("report-b", True, "60", "active"),
        ("disabled-missing", None, 60, "active"),
        ("disabled-string", "true", 60, "active"),
        ("disabled-number", 1, 60, "active"),
        ("disabled-false", False, 60, "active"),
        ("disabled-role", True, 60, "disabled"),
    ):
        config = {"heartbeat_interval_seconds": interval}
        if enabled is not None:
            config["heartbeat_enabled"] = enabled
        await stores.agent_registry.create_agent_role(
            AgentRole(
                company_id=company_id, agent_id=agent_id, display_name=agent_id,
                adapter_config=config, status=status,
            )
        )
    await stores.agent_registry.create_agent_role(
        AgentRole(
            company_id=foreign_id, agent_id="report-b", display_name="Foreign report",
            adapter_config={"heartbeat_enabled": True},
        )
    )
    started = datetime.now(UTC) - timedelta(seconds=90)
    for run_id, company, agent_id, status in (
        ("run_tie_a", company_id, "report-a", AgentRunStatus.RUNNING),
        ("run_tie_b", company_id, "report-a", AgentRunStatus.SUCCEEDED),
        ("run_foreign_report", foreign_id, "report-b", AgentRunStatus.RUNNING),
    ):
        await stores.agent_runs.create_agent_run(
            AgentRun(
                run_id=run_id, company_id=company, agent_id=agent_id, status=status,
                started_at=started, input_event={"payload": {"trigger": "manual_wakeup"}},
            )
        )

    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))
    endpoint = "/api/v1/control-plane/scheduler/heartbeats/run-once"
    body = {"company_id": company_id, "limit": 1}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post(endpoint, json=body)
        assert first.status_code == 200, first.text
        assert first.json()["total"] == 1
        assert first.json()["next_cursor"] == "report-a"
        result, = first.json()["results"]
        assert (result["agent_id"], result["skipped_reason"]) == (
            "report-a", "interval_not_elapsed"
        )
        next_page = await client.post(endpoint, json={**body, "cursor": first.json()["next_cursor"]})
        assert next_page.status_code == 200, next_page.text
        assert next_page.json()["total"] == 1
        assert next_page.json()["next_cursor"] is None
        result, = next_page.json()["results"]
        assert result["agent_id"] == "report-b" and result["status"] == "succeeded"
        fetched = await client.get(f"/api/v1/control-plane/runs/{result['run_id']}")
        assert fetched.status_code == 200
        assert fetched.json()["company_id"] == company_id
        assert fetched.json()["input_event"]["payload"]["input"]["heartbeat_interval_seconds"] == 60
        restarted_page = await client.post(endpoint, json={**body, "cursor": "report-b"})
        assert restarted_page.status_code == 200
        assert restarted_page.json() == {
            "company_id": company_id, "results": [], "total": 0, "next_cursor": None,
        }


@pytest.mark.asyncio
async def test_control_plane_api_blocks_local_adapter_by_default(
    db_session: AsyncSession,
):
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(
        CompanyContext(company_id="cmp_wake_blocked", name="Wake Blocked Test")
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_wake_blocked",
                "agent_id": "local-runner",
                "display_name": "Local Runner",
                "adapter_type": "process",
                "permissions": ["work.execute", "adapter:process", "tool:wakeup"],
                "adapter_config": {
                    "command": [sys.executable, "-c", "print('no')"],
                    "max_cost_usd": 0,
                },
            },
        )
        wake = await client.post(
            "/api/v1/control-plane/agents/local-runner/wake",
            json={"company_id": "cmp_wake_blocked"},
        )
        runs = await client.get(
            "/api/v1/control-plane/runs",
            params={"company_id": "cmp_wake_blocked", "agent_id": "local-runner"},
        )

    assert wake.status_code == 403
    assert wake.json()["detail"] == "local_adapter_disabled"
    assert runs.json()["runs"][0]["status"] == "failed"
    assert runs.json()["runs"][0]["error_category"] == "adapter_disabled"


@pytest.mark.asyncio
async def test_control_plane_api_blocks_enabled_local_adapter_without_allowlist(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_enabled",
        True,
    )
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_allowlist",
        "",
    )
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(
        CompanyContext(company_id="cmp_wake_not_allowed", name="Wake Not Allowed Test")
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_wake_not_allowed",
                "agent_id": "local-runner",
                "display_name": "Local Runner",
                "adapter_type": "process",
                "permissions": ["work.execute", "adapter:process", "tool:wakeup"],
                "adapter_config": {
                    "command": [sys.executable, "-c", "print('no')"],
                    "max_cost_usd": 0,
                },
            },
        )
        wake = await client.post(
            "/api/v1/control-plane/agents/local-runner/wake",
            json={"company_id": "cmp_wake_not_allowed"},
        )
        runs = await client.get(
            "/api/v1/control-plane/runs",
            params={"company_id": "cmp_wake_not_allowed", "agent_id": "local-runner"},
        )

    assert wake.status_code == 403
    assert wake.json()["detail"] == "local_adapter_not_allowlisted"
    assert wake.headers[ERROR_CODE_HEADER] == "control_plane.local_adapter_not_allowlisted"
    assert runs.json()["runs"][0]["status"] == "failed"
    assert runs.json()["runs"][0]["error_category"] == "adapter_not_allowlisted"


@pytest.mark.asyncio
async def test_control_plane_api_rejects_unknown_adapter_definition(
    db_session: AsyncSession,
):
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(
        CompanyContext(company_id="cmp_unknown_adapter", name="Unknown Adapter Test")
    )
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/control-plane/agents",
            json={
                "company_id": "cmp_unknown_adapter",
                "agent_id": "unknown-runner",
                "display_name": "Unknown Runner",
                "adapter_type": "shell_eval",
            },
        )

    assert created.status_code == 400
    assert created.json()["detail"] == "unsupported_adapter_type"
    assert created.headers[ERROR_CODE_HEADER] == "control_plane.unsupported_adapter_type"


@pytest.mark.asyncio
async def test_work_item_activity_cost_summary_includes_attempts_outside_limit(
    db_session: AsyncSession,
) -> None:
    company_id = "cmp_work_cost"
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(CompanyContext(company_id=company_id, name="Work Cost"))
    work = await stores.work_items.create_work_item(
        WorkItem(company_id=company_id, work_item_id="work-cost", title="Report cost")
    )
    path = f"/api/v1/control-plane/work-items/{work.work_item_id}/activity"
    params = {"company_id": company_id, "limit": 1}
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=_session_provider(db_session)))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        empty = await client.get(path, params=params)
        now = datetime(2025, 1, 1, 12, tzinfo=UTC)
        await stores.agent_runs.create_agent_run(
            AgentRun(
                run_id="run-cost-failed", company_id=company_id, agent_id="ops-runner",
                work_item_id=work.work_item_id, status=AgentRunStatus.FAILED,
                started_at=now, completed_at=now + timedelta(seconds=5), cost_usd=0.10,
                metadata={"cost_is_estimate": True},
            )
        )
        await stores.agent_runs.create_agent_run(
            AgentRun(
                run_id="run-cost-retry", company_id=company_id, agent_id="ops-runner",
                work_item_id=work.work_item_id, status=AgentRunStatus.SUCCEEDED,
                started_at=now + timedelta(minutes=1), cost_usd=0.02,
            )
        )
        activity = await client.get(path, params=params)

    assert empty.status_code == 200
    assert empty.json()["cost_summary"] == {
        "run_count": 0,
        "cost_usd": 0,
        "estimated_run_count": 0,
        "unmetered_run_count": 0,
    }
    assert activity.status_code == 200
    body = activity.json()
    assert [item["data"]["run_id"] for item in body["activity"]] == ["run-cost-retry"]
    assert body["cost_summary"] == {
        "run_count": 2,
        "cost_usd": pytest.approx(0.12),
        "estimated_run_count": 1,
        "unmetered_run_count": 0,
    }
