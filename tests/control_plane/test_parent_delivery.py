"""Cross-request delivery claims, owner evidence, and conservative accounting."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import product
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_execution_governance import _postgres_schema_factory

from shared.config import settings
from shared.control_plane.api import create_control_plane_router
from shared.control_plane.api_routes.internal_delivery import create_internal_delivery_router
from shared.control_plane.domain.execution_policy import ExecutionDenied
from shared.control_plane.domain.lifecycle.agent_run_lifecycle import (
    complete_agent_wakeup_run,
    start_agent_wakeup_run,
)
from shared.control_plane.domain.parent_delivery import DELIVERY_ACTION, all_children_pass
from shared.control_plane.execution_models import ExecutionLeaseTable, ExecutionReservationTable
from shared.control_plane.models import (
    AgentRole,
    ArtifactType,
    BudgetPeriod,
    BudgetPolicy,
    BudgetScope,
    CompanyContext,
    Goal,
    WorkItem,
    WorkItemStatus,
)
from shared.control_plane.outcome_models import OutcomeAcceptanceTable
from shared.control_plane.parent_delivery_gateway import (
    ParentDeliveryGateway,
    PJMDeliveryProjection,
)
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import (
    AgentRunTable,
    ArtifactTable,
    AuditEventTable,
    BudgetUsageTable,
    control_plane_metadata,
)
from shared.core.ids import IDPrefix, generate_id
from shared.schemas.event import EventTypes
from shared.schemas.native_delivery import (
    NativeChildProjection,
    NativeChildProjectionResponse,
    native_task_hash,
)

_PJM_URL = "http://pjm-agent:8012"
_DIGEST = "b" * 64
_HEAD = "c" * 40
_NATIVE_PROVENANCE = (ArtifactType.RUN_WALKTHROUGH, "pjm-agent")


@pytest_asyncio.fixture
async def parent_delivery_sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(control_plane_metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _child(wp_id: int) -> dict:
    return {
        "child_wp_id": wp_id,
        "status": "completed",
        "task_id": f"task_{wp_id}",
        "workflow_id": f"workflow_{wp_id}",
        "qa_receipt": {
            "run_id": generate_id(IDPrefix.AGENT_RUN).removeprefix("run_"),
            "gitlab_project_id": 45,
            "mr_iid": wp_id,
            "agent_name": "dev-agent",
            "commit_sha": _HEAD,
            "verdict": "PASS",
            "source_evidence": {
                "gitlab_project_id": 45,
                "mr_iid": wp_id,
                "head_sha": _HEAD,
                "qa_trigger_event_id": generate_id(IDPrefix.EVENT),
                "runtime_target": "agents/dev_agent",
                "report_sha256": _DIGEST,
                "manifest_sha256": _DIGEST,
                "files_checked": 2,
                "scope": "runtime-python-l0",
            },
        },
        "cost": {"status": "unknown"},
        "forge_source_provenance": "unverified",
    }


@pytest.mark.parametrize(
    "reused_field", ["task_id", "workflow_id", "run_id", "qa_trigger_event_id"]
)
def test_same_execution_cannot_count_for_two_children(reused_field):
    children = [_child(2), _child(3)]
    payloads = children
    if reused_field in {"run_id", "qa_trigger_event_id"}:
        payloads = [child["qa_receipt"] for child in children]
        if reused_field == "qa_trigger_event_id":
            payloads = [receipt["source_evidence"] for receipt in payloads]
    payloads[1][reused_field] = payloads[0][reused_field]
    assert not all_children_pass(
        [NativeChildProjection.model_validate(child) for child in children]
    )


async def _seed(factory, *, budget=True, approval_required=False):
    async with factory() as session:
        stores = ControlPlaneStores(session)
        company = await stores.companies.create_company(CompanyContext(name="Native delivery"))
        goal = await stores.goals.create_goal(Goal(company_id=company.company_id, title="Deliver"))
        work = await stores.work_items.create_work_item(
            WorkItem(
                company_id=company.company_id,
                goal_id=goal.goal_id,
                title="Build",
                status=WorkItemStatus.BLOCKED,
                approval_required=approval_required,
            )
        )
        rm = await stores.agent_registry.create_agent_role(
            AgentRole(
                company_id=company.company_id,
                agent_id="requirement-manager",
                display_name="Requirement intake",
                adapter_type="http",
            )
        )
        pjm = await stores.agent_registry.create_agent_role(
            AgentRole(
                company_id=company.company_id,
                agent_id="pjm-agent",
                display_name="PJM",
                adapter_type="http",
                permissions=["work.execute", "adapter:http", f"tool:{DELIVERY_ACTION}"],
                adapter_config={"base_url": _PJM_URL, "action": DELIVERY_ACTION, "max_cost_usd": 3},
            )
        )
        if budget:
            await stores.budgets.create_budget_policy(
                BudgetPolicy(
                    company_id=company.company_id,
                    scope=BudgetScope.AGENT,
                    scope_id=pjm.agent_id,
                    period=BudgetPeriod.TOTAL,
                    limit_usd=5,
                )
            )
        intake_id = generate_id(IDPrefix.AGENT_RUN)
        intake = await start_agent_wakeup_run(
            stores.agent_operations,
            rm,
            run_id=intake_id,
            input_payload={"action": "ingest"},
            actor_id="test",
            trace_id=intake_id,
            goal_id=goal.goal_id,
            work_item_id=work.work_item_id,
            trigger="work_item_run",
        )
        receipt = {
            "company_id": company.company_id,
            "goal_id": goal.goal_id,
            "work_item_id": work.work_item_id,
            "agent_id": rm.agent_id,
            "runtime_id": rm.agent_id,
            "run_id": intake_id,
            "trace_id": intake_id,
            "request_hash": _DIGEST,
        }
        intake_artifact, _ = await complete_agent_wakeup_run(
            stores.agent_operations,
            rm,
            run_id=intake_id,
            input_event=intake.input_event,
            output={
                "status": "recorded",
                "adapter": "http",
                "native_request_hash": _DIGEST,
                "response": {
                    "executor_receipt": receipt,
                    "native_result": {"status": "ok", "requirement_ids": ["req_prod"]},
                },
            },
            actor_id="test",
            trace_id=intake_id,
            goal_id=goal.goal_id,
            work_item_id=work.work_item_id,
            trigger="work_item_run",
        )
        await session.commit()
        return SimpleNamespace(
            work=work,
            intake_artifact=intake_artifact,
            selectors={
                "company_id": company.company_id,
                "intake_run_id": intake_id,
                "parent_wp_id": 1,
            },
            owner_context={
                "company_id": company.company_id,
                "goal_id": goal.goal_id,
                "work_item_id": work.work_item_id,
                "trace_id": intake_id,
                "native_intake": {
                    "control_plane_run_id": intake_id,
                    "native_request_hash": _DIGEST,
                },
                "requirement_id": "req_prod",
                "requirement_hash": _DIGEST,
                "project_id": 17,
                "handoff_event_id": generate_id(IDPrefix.EVENT),
            },
        )


async def _review_delivery(factory, client, scoped_url, seeded, artifact_id):
    work_url = scoped_url.removesuffix("/delivery")
    company_id = seeded.work.company_id
    work_item_id = seeded.work.work_item_id
    close_body = {"company_id": company_id}
    review_body = {
        "company_id": company_id,
        "artifact_id": artifact_id,
        "verdict": "accepted",
        "reason": "Reviewed each child's source evidence.",
    }

    async def outcome_state():
        async with factory() as session:
            work = await ControlPlaneStores(session).work_items.get_work_item(work_item_id)
            reviews = await session.execute(
                select(OutcomeAcceptanceTable.__table__).where(
                    OutcomeAcceptanceTable.company_id == company_id,
                    OutcomeAcceptanceTable.work_item_id == work_item_id,
                )
            )
            audits = await session.scalars(
                select(AuditEventTable).where(
                    AuditEventTable.company_id == company_id,
                    AuditEventTable.work_item_id == work_item_id,
                )
            )
            return work, set(reviews), {
                (audit.audit_event_id, audit.action, audit.detail.get("command")) for audit in audits
            }

    async def set_provenance(artifact_type, creator):
        async with factory.begin() as session:
            artifact = await session.get(ArtifactTable, artifact_id)
            artifact.artifact_type = artifact_type.value
            artifact.created_by_agent_id = creator

    async def reject_provenance(phase, route, body):
        before = await outcome_state()
        for pair in product(ArtifactType, ("pjm-agent", None, "dev-agent")):
            if pair == _NATIVE_PROVENANCE:
                continue
            await set_provenance(*pair)
            read = await client.get(scoped_url, params=seeded.selectors)
            assert (read.status_code, read.headers.get("X-Error-Code")) == (
                409, "control_plane.delivery_evidence_integrity_failed",
            ), (phase, pair)
            denied = await client.post(f"{work_url}/{route}", json=body)
            assert (
                denied.status_code,
                denied.headers.get("X-Error-Code"),
                await outcome_state() == before,
            ) == (409, "control_plane.native_delivery_artifact_required", True), (phase, pair)
        await set_provenance(*_NATIVE_PROVENANCE)

    await reject_provenance("first", "accept", review_body)
    outcome = await client.post(f"{work_url}/accept", json=review_body)
    assert outcome.status_code == 200, outcome.text
    acceptance_id = outcome.json()["acceptance"]["acceptance_id"]
    before_close = await outcome_state()
    _, reviews, audits = before_close
    assert {review.acceptance_id for review in reviews} == {acceptance_id}
    assert sum(action == "outcome.accepted" for _, action, _ in audits) == 1

    await reject_provenance("replay", "accept", review_body)
    replay = await client.post(f"{work_url}/accept", json=review_body)
    assert replay.status_code == 200 and replay.json() == outcome.json(), replay.text
    assert await outcome_state() == before_close

    await reject_provenance("close", "close", close_body)
    closed = await client.post(f"{work_url}/close", json=close_body)
    assert closed.status_code == 200 and closed.json()["status"] == "completed", closed.text
    closed_work, closed_reviews, closed_audits = await outcome_state()
    assert closed_work.status == WorkItemStatus.COMPLETED
    assert closed_reviews == reviews
    assert audits <= closed_audits
    assert [command for _, _, command in closed_audits - audits] == ["close"]


async def _exercise_delivery(factory, monkeypatch, *, concurrent=False, legacy_run=False):
    seeded = await _seed(factory)
    scoped_url = f"/api/v1/control-plane/work-items/{seeded.work.work_item_id}/delivery"
    owner_context = dict(seeded.owner_context)
    dev_event_id = generate_id(IDPrefix.EVENT)
    children = [_child(2), _child(3)]
    roster_ids = [2, 3]
    task_body = {"id": 2, "title": "Released task", "description": "Original input"}
    release_attempts = []
    missing_response = True
    block_reads = False

    def project(parent_status):
        released = parent_status == "released"
        return PJMDeliveryProjection(
            status=parent_status,
            parent_wp_id=1,
            delivery_context=owner_context,
            wbs_approval_id="apr_exact",
            child_wp_ids=roster_ids if released else [],
            child_task_hashes={"2": native_task_hash(task_body), "3": native_task_hash({"id": 3})} if released else {},
            dev_handoff_event_id=dev_event_id if released else None,
        )

    async def get_roster(self, parent, scope):
        assert not block_reads
        assert parent == 1
        assert scope["intake_run_id"] == seeded.selectors["intake_run_id"]
        return project("released" if "delivery_run_id" in owner_context else "ready_for_release")

    async def release_roster(self, parent, scope):
        nonlocal missing_response
        assert parent == 1 and scope["wbs_approval_id"] == "apr_exact"
        async with factory() as session:
            stores = ControlPlaneStores(session)
            run = await stores.agent_runs.get_agent_run(scope["delivery_run_id"])
            assert run.status == "running"
            work = await stores.work_items.get_work_item(seeded.work.work_item_id)
            assert work.metadata == {
                "native_delivery_run_id": run.run_id,
                "native_delivery_intake_run_id": seeded.selectors["intake_run_id"],
                "native_delivery_parent_wp_id": seeded.selectors["parent_wp_id"],
            }
            reservation = await session.scalar(select(ExecutionReservationTable))
            assert reservation.amount_usd == Decimal("3") and reservation.state == "reserved"
        release_attempts.append(scope["delivery_run_id"])
        owner_context.update(delivery_run_id=scope["delivery_run_id"], wbs_approval_id="apr_exact")
        if missing_response:
            missing_response = False
            raise ExecutionDenied("delivery_owner_unavailable", 502)
        return project("released")

    async def get_children(self, request):
        assert not block_reads
        assert request.child_wp_ids == sorted(roster_ids)
        assert request.dev_handoff_event_id == dev_event_id
        return NativeChildProjectionResponse.model_validate({"children": deepcopy(children)})

    monkeypatch.setattr(ParentDeliveryGateway, "get_roster", get_roster)
    monkeypatch.setattr(ParentDeliveryGateway, "release_roster", release_roster)
    monkeypatch.setattr(ParentDeliveryGateway, "get_children", get_children)

    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=factory))
    app.include_router(create_internal_delivery_router(factory))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://control-plane",
    ) as client:
        attempt = await client.post(
            scoped_url.removesuffix("/delivery") + "/accept",
            json={
                "company_id": seeded.work.company_id,
                "artifact_id": seeded.intake_artifact,
                "verdict": "accepted",
                "reason": "Intake alone.",
            },
        )
        assert attempt.status_code == 400, attempt.text
        result = await client.get(scoped_url, params=seeded.selectors)
        assert result.status_code == 200 and result.json()["status"] == "ready_for_release", (
            result.text
        )
        result = await client.post(f"{scoped_url}/start", json=seeded.selectors)
        assert result.status_code == 502, result.text
        result = await client.post(f"{scoped_url}/start", json=seeded.selectors)
        assert result.status_code == 200 and result.json()["status"] == "released", result.text
        delivery_run_id = result.json()["delivery_run_id"]
        assert release_attempts == [delivery_run_id]
        agent_url = "/api/v1/control-plane/agents/pjm-agent"
        updated_role = await client.put(
            agent_url,
            json={
                "company_id": seeded.work.company_id,
                "agent_id": "pjm-agent",
                "display_name": "PJM",
                "adapter_type": "builtin",
            },
        )
        assert updated_role.status_code == 200, updated_role.text
        authority_path = "/api/v1/internal/native-delivery/authorize"
        authority_body = {
            "delivery_context": owner_context,
            "parent_wp_id": 1,
            "dev_handoff_event_id": dev_event_id,
            "child_wp_id": 2,
            "task_hash": native_task_hash(task_body),
        }
        headers = {"X-Internal-Key": "unit-internal"}
        assert (await client.post(authority_path, json=authority_body)).status_code == 401
        assert (await client.post(authority_path, json=authority_body, headers=headers)).status_code == 204
        wrong_body = {**authority_body, "task_hash": native_task_hash({**task_body, "description": "Changed input"})}
        assert (await client.post(authority_path, json=wrong_body, headers=headers)).status_code == 409
        with monkeypatch.context() as disabled:
            disabled.setattr(settings, "delivery_handoff_enabled", False)
            assert (await client.post(authority_path, json=authority_body, headers=headers)).status_code == 404
        async with factory() as session:
            run = await session.get(AgentRunTable, delivery_run_id)
            metadata = run.metadata_json.copy()
            assert metadata["adapter_type"] == "http"
            if legacy_run:
                del metadata["adapter_type"]
                run.metadata_json = metadata
            lease = await session.scalar(select(ExecutionLeaseTable))
            original_expiry = lease.expires_at
            lease.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
        assert (await client.post(authority_path, json=authority_body, headers=headers)).status_code == 409
        async with factory() as session:
            lease = await session.scalar(select(ExecutionLeaseTable))
            lease.expires_at = original_expiry
            await session.commit()
        result = await client.post(
            f"{scoped_url}/start", json={**seeded.selectors, "parent_wp_id": 9}
        )
        assert result.status_code == 409, result.text

        children[1]["qa_receipt"]["source_evidence"]["mr_iid"] = 99
        result = await client.post(f"{scoped_url}/complete", json=seeded.selectors)
        assert result.status_code == 409, result.text
        children[1]["qa_receipt"]["source_evidence"]["mr_iid"] = 3
        roster_ids.append(4)
        result = await client.post(f"{scoped_url}/complete", json=seeded.selectors)
        assert result.status_code == 409, result.text
        roster_ids.pop()
        result = await client.get(scoped_url, params=seeded.selectors)
        assert result.json()["status"] == "ready_to_complete", result.text
        completion = [client.post(f"{scoped_url}/complete", json=seeded.selectors)]
        if concurrent:
            completion.append(client.post(f"{scoped_url}/complete", json=seeded.selectors))
        results = await asyncio.gather(*completion)
        result = results[0]
        assert result.status_code == 200 and result.json()["status"] == "completed", result.text
        assert all(response.json() == result.json() for response in results)
        assert result.json()["delivery_run_id"] == delivery_run_id
        artifact_id = result.json()["evidence_artifact_id"]
        assert artifact_id and len(result.json()["evidence_artifact_hash"]) == 64
        block_reads = True
        assert (await client.post(authority_path, json=authority_body, headers=headers)).status_code == 409
        replay = await client.post(f"{scoped_url}/complete", json=seeded.selectors)
        assert replay.json() == result.json()
        read = await client.get(scoped_url, params=seeded.selectors)
        assert read.json() == result.json()
        assert read.json()["company_id"] == seeded.work.company_id
        assert read.json()["goal_id"] == seeded.work.goal_id
        assert read.json()["work_item_id"] == seeded.work.work_item_id
        role = await client.get(agent_url, params={"company_id": seeded.work.company_id})
        assert role.status_code == 200 and role.json()["adapter_type"] == "builtin", role.text
        other_parent = await client.post(
            f"{scoped_url}/start", json={**seeded.selectors, "parent_wp_id": 9}
        )
        assert other_parent.status_code == 409, other_parent.text
        other_run = await client.post(
            scoped_url.removesuffix("/delivery") + "/run",
            json={"company_id": seeded.work.company_id, "agent_id": "pjm-agent"},
        )
        assert other_run.status_code == 409 and "work_item_bound_to_native_delivery" in other_run.text
        async with factory() as session:
            original = await session.get(ArtifactTable, artifact_id)
            assert original.run_id == delivery_run_id
            assert original.metadata_json["evidence"]["adapter_type"] == "http"
            duplicate = await client.post("/api/v1/control-plane/artifacts", json={
                "company_id": seeded.work.company_id, "artifact_type": "run_walkthrough",
                "title": original.title, "uri": original.uri, "content_hash": original.content_hash,
                "run_id": original.run_id, "goal_id": original.goal_id, "work_item_id": original.work_item_id,
                "created_by_agent_id": original.created_by_agent_id, "metadata": original.metadata_json,
            })
        assert duplicate.status_code == 201, duplicate.text
        other_artifact = await client.post(scoped_url.removesuffix("/delivery") + "/accept", json={
            "company_id": seeded.work.company_id, "artifact_id": duplicate.json()["artifact_id"],
            "verdict": "accepted", "reason": "A copy with identical bytes.",
        })
        assert other_artifact.status_code == 409 and "native_delivery_artifact_required" in other_artifact.text
        await _review_delivery(factory, client, scoped_url, seeded, artifact_id)
        assert (await client.get(scoped_url, params=seeded.selectors)).json() == result.json()

        async with factory() as session:
            artifact = await session.get(ArtifactTable, artifact_id)
            artifact.content_hash = "0" * 64
            await session.commit()
        corrupted = await client.post(f"{scoped_url}/complete", json=seeded.selectors)
        assert corrupted.status_code == 409, corrupted.text

    async with factory() as session:
        transitions = (EventTypes.AGENT_RUN_STARTED, EventTypes.AGENT_RUN_SUCCEEDED)
        audits = (
            await session.scalars(
                select(AuditEventTable).where(
                    AuditEventTable.run_id == delivery_run_id,
                    AuditEventTable.action.in_(transitions),
                )
            )
        ).all()
        assert sorted((audit.action, audit.detail["adapter_type"]) for audit in audits) == [
            (action, "http") for action in transitions
        ]
        lease = await session.scalar(select(ExecutionLeaseTable))
        reservation = await session.scalar(select(ExecutionReservationTable))
        assert lease.state == "succeeded" and reservation.state == "settled"
        usage = (await session.scalars(select(BudgetUsageTable))).all()
        assert len(usage) == 1 and usage[0].cost_usd == 3
        assert usage[0].metadata_json["charged_ceiling"] is True


@pytest.fixture
def native_flags(monkeypatch):
    monkeypatch.setattr(settings, "app_env", "test")
    monkeypatch.setattr(settings, "native_executor_enabled", True)
    monkeypatch.setattr(settings, "internal_service_key", "unit-internal")
    monkeypatch.setattr(settings, "delivery_handoff_enabled", True)
    monkeypatch.setattr(settings, "control_plane_http_adapter_allowlist", _PJM_URL)
    monkeypatch.setattr(settings, "pjm_agent_url", _PJM_URL)
    monkeypatch.setattr(settings, "control_plane_operators_json", "")


@pytest.mark.asyncio
async def test_delivery_recovers_lost_response_and_settles_once(
    parent_delivery_sessions,
    native_flags,
    monkeypatch,
):
    await _exercise_delivery(parent_delivery_sessions, monkeypatch, legacy_run=True)


@pytest.mark.asyncio
async def test_delivery_postgres_run_and_reservation_are_durable(native_flags, monkeypatch):
    async with _postgres_schema_factory("native_parent_delivery") as factory:
        await _exercise_delivery(factory, monkeypatch, concurrent=True)


@pytest.mark.parametrize(
    ("budget", "approval_required", "detail"),
    [
        (False, False, "execution_budget_required"),
        (True, True, "execution_approval_required"),
    ],
)
@pytest.mark.asyncio
async def test_delivery_does_not_dispatch_without_required_governance(
    parent_delivery_sessions,
    native_flags,
    monkeypatch,
    budget,
    approval_required,
    detail,
):
    seeded = await _seed(
        parent_delivery_sessions, budget=budget, approval_required=approval_required
    )

    async def get_roster(self, parent, scope):
        return PJMDeliveryProjection(
            status="ready_for_release",
            parent_wp_id=parent,
            delivery_context=seeded.owner_context,
            wbs_approval_id="apr_exact",
            child_wp_ids=[],
        )

    async def no_release(self, *args):
        pytest.fail("Release left the control plane before governance allowed it")

    monkeypatch.setattr(ParentDeliveryGateway, "get_roster", get_roster)
    monkeypatch.setattr(ParentDeliveryGateway, "release_roster", no_release)
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=parent_delivery_sessions))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://control-plane",
    ) as client:
        response = await client.post(
            f"/api/v1/control-plane/work-items/{seeded.work.work_item_id}/delivery/start",
            json=seeded.selectors,
        )
        assert response.status_code == 403 and detail in response.text
    async with parent_delivery_sessions() as session:
        assert await session.scalar(select(ExecutionLeaseTable)) is None
        work = await ControlPlaneStores(session).work_items.get_work_item(seeded.work.work_item_id)
        assert not (work.metadata or {}).get("native_delivery_run_id")
