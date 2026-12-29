"""Synthetic acceptance of the durable L1 evidence-to-release loop.

This exercises the Control Plane and evolution runtime SQL stores together. The
50 paired cases are fixed fixtures; no model/provider call is made or implied.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from shared.config import settings
from shared.control_plane.api_routes.evolution_releases import create_evolution_release_router
from shared.control_plane.approval_store import SqlAlchemyControlPlaneApprovalStore
from shared.control_plane.domain.execution_policy import ExecutionDenied
from shared.control_plane.evolution_deployment_gateway import HttpEvolutionDeploymentGateway
from shared.control_plane.evolution_deployment_models import EvolutionDeploymentTable
from shared.control_plane.evolution_deployment_store import SqlAlchemyEvolutionDeploymentStore
from shared.control_plane.evolution_evaluation_store import (
    SqlAlchemyControlPlaneEvolutionEvaluationStore,
)
from shared.control_plane.evolution_evaluation_use_cases import record_evaluation_comparison
from shared.control_plane.evolution_proposal_store import (
    SqlAlchemyControlPlaneEvolutionProposalStore,
)
from shared.control_plane.models import (
    ApprovalRequest,
    ApprovalStatus,
    CompanyContext,
    EvolutionProposal,
    EvolutionTier,
)
from shared.control_plane.operator_auth import OperatorPrincipal, require_operator
from shared.control_plane.tables import (
    ApprovalRequestTable,
    AuditEventTable,
    control_plane_metadata,
)
from shared.control_plane.unit_of_work import ControlPlaneUnitOfWork
from shared.evolution.db.release_store import SqlAlchemySkillReleaseStore
from shared.evolution.db.release_tables import EvolutionSkillRelease, EvolutionSkillReleaseCommand
from shared.evolution.db.repository import EvolutionRepository
from shared.evolution.db.tables import (
    EvolutionExperiment,
    EvolutionSkillConfig,
    evolution_metadata,
)
from shared.evolution.evaluation_batch import (
    EvalCase,
    EvalResult,
    EvaluationBatch,
    EvaluationPolicy,
)
from shared.evolution.release_contract import SkillReleaseCommand, canonical_hash, skill_config_hash


@asynccontextmanager
async def _postgres_schema_factory() -> AsyncIterator[
    tuple[async_sessionmaker[AsyncSession], async_sessionmaker[AsyncSession]]
]:
    raw_url = os.getenv("TEST_DATABASE_URL")
    if not raw_url:
        pytest.skip("Set TEST_DATABASE_URL for PostgreSQL evolution loop acceptance")
    url = make_url(raw_url)
    if not url.drivername.startswith("postgresql"):
        pytest.skip("TEST_DATABASE_URL must use PostgreSQL for isolated-schema acceptance")
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+asyncpg")

    schema = f"test_evolution_loop_{uuid4().hex}"
    root_engine = create_async_engine(url)
    async with root_engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped_engine = root_engine.execution_options(schema_translate_map={None: schema})
    try:
        async with scoped_engine.begin() as connection:
            await connection.run_sync(control_plane_metadata.create_all)
            await connection.run_sync(evolution_metadata.create_all)
        yield (
            async_sessionmaker(scoped_engine, expire_on_commit=False),
            async_sessionmaker(scoped_engine, expire_on_commit=False),
        )
    finally:
        async with scoped_engine.begin() as connection:
            await connection.run_sync(evolution_metadata.drop_all)
            await connection.run_sync(control_plane_metadata.drop_all)
        async with root_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await root_engine.dispose()


def _batch(evaluation_id: str, revision: str, quality: float) -> EvaluationBatch:
    cases = tuple(
        EvalCase(
            case_id=f"frozen-{index:02d}", case_revision="frozen-v2",
            expects_policy_denial=index == 0,
        )
        for index in range(50)
    )
    results = tuple(
        EvalResult(
            result_id=f"{evaluation_id}-{index:02d}",
            case_id=case.case_id,
            config_revision=revision,
            accepted=index >= 2,
            policy_denied=case.expects_policy_denial,
            quality=quality if index >= 2 else 0,
            total_attempt_cost_usd=0.06 if index == 1 else 0.02,
            latency_ms=300 if index == 1 else 100,
            human_interventions=int(index == 1),
        )
        for index, case in enumerate(cases)
    )
    return EvaluationBatch(
        evaluation_id=evaluation_id,
        dataset_revision="frozen-dataset-v2",
        config_revision=revision,
        budget_usd=5,
        cases=cases,
        results=results,
    )


def _skill(version: int, status: str, prompt: str) -> EvolutionSkillConfig:
    return EvolutionSkillConfig(
        skill_id="acceptance-editor",
        version=str(version),
        status=status,
        system_prompt=prompt,
        parameters={"temperature": 0},
        few_shot_examples=[{"input": "fixture", "output": "deterministic"}],
        output_format="json",
        target_model="synthetic-fixture",
    )


@pytest.mark.asyncio
async def test_synthetic_50_case_evolution_release_and_regression_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _postgres_schema_factory() as (control_plane_factory, evolution_factory):
        company_id = settings.control_plane_company_id
        proposal_id = f"evo_accept_{uuid4().hex[:12]}"
        skill_id = "acceptance-editor"
        actor = "synthetic-acceptance-operator"
        source_metadata = {"source": "synthetic-acceptance"}

        async with control_plane_factory() as control_session:
            proposals = SqlAlchemyControlPlaneEvolutionProposalStore(control_session)
            await proposals.create_company(CompanyContext(company_id=company_id, name="Acceptance"))
            proposal = await proposals.create_evolution_proposal(
                EvolutionProposal(
                    proposal_id=proposal_id,
                    company_id=company_id,
                    tier=EvolutionTier.L1,
                    scope=f"agent:writer/skill:{skill_id}",
                    expected_benefit="Improve deterministic fixture quality",
                    risk="Synthetic regression may require restoring baseline",
                    metadata=source_metadata,
                )
            )
            report = await record_evaluation_comparison(
                SqlAlchemyControlPlaneEvolutionEvaluationStore(control_session),
                company_id=company_id,
                proposal_id=proposal.proposal_id,
                baseline=_batch(f"{proposal_id}-base", f"{skill_id}@1", 0.80),
                candidate=_batch(f"{proposal_id}-candidate", f"{skill_id}@2", 0.92),
                policy=EvaluationPolicy(
                    minimum_sample_count=50,
                    minimum_candidate_accepted_quality=0.70,
                    maximum_cost_per_accepted_outcome_usd=1.0,
                ),
                actor_id=actor,
            )
            for arm in ("baseline", "candidate"):
                metrics = report.comparison_report[arm]
                assert metrics["sample_count"] == 50
                assert metrics["policy_denial_count"] == 1
                assert metrics["policy_violation_count"] == 0
                assert metrics["accepted_count"] == 48
                assert metrics["total_attempt_cost_usd"] == pytest.approx(1.04)
                assert metrics["cost_per_accepted_outcome_usd"] == pytest.approx(1.04 / 48)
                assert metrics["mean_latency_ms"] == 104
                assert metrics["total_human_interventions"] == 1
            await control_session.commit()

            baseline = _skill(1, "active", "baseline frozen prompt")
            candidate = _skill(2, "candidate", "candidate frozen prompt")
            async with evolution_factory() as evolution_session:
                evolution_session.add_all([baseline, candidate])
                await evolution_session.commit()

                release_body = dict(
                    company_id=company_id,
                    evaluation_report_id=report.evaluation_report_id,
                    skill_id=skill_id,
                    agent_id="writer",
                    baseline_version=1,
                    candidate_version=2,
                    baseline_config_hash=skill_config_hash(baseline),
                    candidate_config_hash=skill_config_hash(candidate),
                )
                deployment_store = SqlAlchemyEvolutionDeploymentStore(control_session)

                async def authorize(action: str, payload: dict) -> ApprovalRequest | None:
                    try:
                        await deployment_store.prepare(
                            proposal_id=proposal_id, action=action, actor_id=actor, **payload,
                        )
                    except ExecutionDenied as exc:
                        if "skill_release_approval_required" not in str(exc):
                            raise
                        pending = await control_session.scalar(
                            select(ApprovalRequestTable).where(
                                ApprovalRequestTable.company_id == payload["company_id"],
                                ApprovalRequestTable.metadata_json["action"].as_string() == action,
                            ).order_by(ApprovalRequestTable.created_at.desc())
                        )
                        assert pending is not None and pending.status == "pending"
                        approval_store = SqlAlchemyControlPlaneApprovalStore(control_session)
                        approved = await approval_store.resolve_approval(
                            pending.approval_id,
                            status=ApprovalStatus.APPROVED,
                            resolved_by="synthetic-review-board",
                        )
                        await control_session.commit()
                        return approved
                    return None

                async def apply_and_ack(action: str, payload: dict) -> dict:
                    await authorize(action, payload)
                    command = await deployment_store.prepare(
                        proposal_id=proposal_id, action=action, actor_id=actor, **payload,
                    )
                    response = await SqlAlchemySkillReleaseStore(evolution_session).apply(command)
                    await evolution_session.commit()
                    await deployment_store.acknowledge(command, response, actor_id=actor)
                    await control_session.commit()
                    return response

                shadow = await apply_and_ack("shadow", release_body)
                assert shadow["state"] == "shadow"
                approved_canary = await authorize("canary", release_body)
                assert approved_canary is not None
                applied = []
                looked_up = []
                lookup_transactions = []
                request_session: ContextVar[AsyncSession] = ContextVar("request_session")
                lookup_paused = asyncio.Event()
                resume_lookup = asyncio.Event()

                async def lose_ack(_gateway, command: SkillReleaseCommand) -> None:
                    async with evolution_factory() as receiver:
                        await SqlAlchemySkillReleaseStore(receiver).apply(command)
                        await receiver.commit()
                    applied.append(command)
                    raise httpx.ReadTimeout("canary response lost after receiver commit")

                async def lookup(_gateway, command: SkillReleaseCommand) -> dict | None:
                    looked_up.append(command)
                    lookup_transactions.append(request_session.get().in_transaction())
                    lookup_number = len(looked_up)
                    if lookup_number == 2:
                        raise httpx.ReadTimeout("canary receipt lookup timed out")
                    if lookup_number == 3:
                        return None
                    async with evolution_factory() as receiver:
                        receipt = await SqlAlchemySkillReleaseStore(receiver).get_command(
                            command.command_id,
                            skill_id=command.skill_id,
                            baseline_version=command.baseline_version,
                            candidate_version=command.candidate_version,
                        )
                    if receipt is None:
                        return None
                    assert receipt["payload_hash"] == canonical_hash(command.model_dump(mode="json"))
                    assert receipt["deployment_id"] == command.deployment_id
                    if lookup_number == 4:
                        lookup_paused.set()
                        await resume_lookup.wait()
                    return receipt["response"]

                async def get_uow() -> AsyncIterator[ControlPlaneUnitOfWork]:
                    async with control_plane_factory() as session:
                        token = request_session.set(session)
                        try:
                            yield ControlPlaneUnitOfWork(session)
                        finally:
                            request_session.reset(token)

                async def read_pending() -> SkillReleaseCommand:
                    async with control_plane_factory() as reader:
                        return await SqlAlchemyEvolutionDeploymentStore(reader).pending(
                            company_id=company_id, proposal_id=proposal_id,
                        )

                monkeypatch.setattr(HttpEvolutionDeploymentGateway, "apply", lose_ack)
                monkeypatch.setattr(HttpEvolutionDeploymentGateway, "lookup", lookup)
                app = FastAPI()
                app.include_router(create_evolution_release_router(get_uow=get_uow))
                app.dependency_overrides[require_operator] = lambda: OperatorPrincipal(
                    actor, frozenset({company_id}), frozenset({"evolution:release"})
                )
                release_path = f"/evolution-proposals/{proposal_id}/release"
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://control-plane",
                ) as client:
                    async def reconcile() -> httpx.Response:
                        return await client.post(
                            f"{release_path}/reconcile", params={"company_id": company_id},
                        )

                    lost_ack = await client.post(release_path, json={**release_body, "action": "canary"})
                    assert lost_ack.status_code == 502
                    assert "evolution_release_pending_reconciliation" in lost_ack.text

                    pending = await read_pending()
                    assert pending.action == "canary"
                    assert pending.approval_id == approved_canary.approval_id
                    assert applied == [pending]

                    for status, reason in (
                        (502, "evolution_release_pending_reconciliation"),
                        (409, "release_not_applied_pending_review"),
                    ):
                        failed = await reconcile()
                        assert failed.status_code == status
                        assert failed.headers["X-Error-Code"] == f"control_plane.{reason}"
                        assert await read_pending() == pending

                    async with asyncio.timeout(30), asyncio.TaskGroup() as requests:
                        stale = requests.create_task(reconcile())
                        await lookup_paused.wait()
                        reconciled = await reconcile()
                        resume_lookup.set()

                    assert reconciled.status_code == 200
                    canary = reconciled.json()
                    stale_response = stale.result()
                    assert stale_response.status_code == 409
                    assert stale_response.headers["X-Error-Code"] == (
                        "control_plane.evolution_release_owner_lost"
                    )

                assert applied == [pending]
                assert looked_up == [pending] * 5
                async with control_plane_factory() as reader:
                    deployment = await reader.get(EvolutionDeploymentTable, pending.deployment_id)
                    assert deployment is not None and deployment.state == "canary"
                    assert deployment.command == pending.model_dump(mode="json")
                    assert deployment.acknowledgement == canary
                    approvals = await reader.scalars(
                        select(ApprovalRequestTable).where(
                            ApprovalRequestTable.company_id == company_id,
                            ApprovalRequestTable.metadata_json["action"].as_string() == "canary",
                        )
                    )
                    assert approvals.one().approval_id == pending.approval_id
                    assert await SqlAlchemyControlPlaneApprovalStore(reader).get_approval(
                        approved_canary.approval_id
                    ) == approved_canary

                async with evolution_factory() as reader:
                    commands = await reader.scalars(
                        select(EvolutionSkillReleaseCommand).where(
                            EvolutionSkillReleaseCommand.deployment_id == pending.deployment_id,
                            EvolutionSkillReleaseCommand.response["state"].as_string() == "canary",
                        )
                    )
                    receipt = commands.one()
                    assert receipt.command_id == pending.command_id
                    assert receipt.response == canary
                    release = await reader.get(EvolutionSkillRelease, pending.deployment_id)
                    assert release is not None and release.state == "canary"
                    assert (release.baseline_config_hash, release.candidate_config_hash) == (
                        release_body["baseline_config_hash"], release_body["candidate_config_hash"],
                    )
                    experiments = await reader.scalars(
                        select(EvolutionExperiment).where(EvolutionExperiment.skill_id == skill_id)
                    )
                    experiment = experiments.one()
                    assert experiment.experiment_id == canary["experiment_id"]
                    assert (experiment.control_version, experiment.candidate_version) == (1, 2)
                assert canary["state"] == "canary"

                # Simulated observations pass the canary gate, permitting the
                # synthetic promotion. This is fixed data, not a live experiment.
                experiment = await evolution_session.scalar(
                    select(EvolutionExperiment).where(
                        EvolutionExperiment.experiment_id == canary["experiment_id"]
                    )
                )
                assert experiment is not None
                experiment.control_results = [0.80] * 50
                experiment.candidate_results = [0.92] * 50
                await evolution_session.commit()
                promoted = await apply_and_ack("promote", release_body)
                assert promoted["state"] == "active"

                async with control_plane_factory() as reader:
                    reloaded = await SqlAlchemyControlPlaneEvolutionProposalStore(
                        reader
                    ).get_evolution_proposal(proposal_id)
                assert reloaded is not None
                release_metadata = {key: value for key, value in release_body.items() if key != "company_id"}
                assert reloaded.metadata == {
                    **source_metadata,
                    **release_metadata,
                    "deployment_id": promoted["deployment_id"],
                    "experiment_id": promoted["experiment_id"],
                    "deployed_skill_version": release_body["candidate_version"],
                }
                rollback_body = {
                    "company_id": reloaded.company_id,
                    **{key: reloaded.metadata[key] for key in release_metadata},
                }

                # Inject a post-promotion regression observation, then apply the
                # approved rollback command. The frozen baseline row is restored.
                experiment = await evolution_session.scalar(
                    select(EvolutionExperiment).where(
                        EvolutionExperiment.experiment_id == canary["experiment_id"]
                    )
                )
                assert experiment is not None
                experiment.control_results = [0.80] * 50
                experiment.candidate_results = [0.20] * 50
                await evolution_session.commit()
                rolled_back = await apply_and_ack("rollback", rollback_body)
                assert rolled_back["state"] == "rolled_back"

                restored = await EvolutionRepository(evolution_session).get_active_skill(skill_id)
                retired_candidate = await EvolutionRepository(evolution_session).get_skill_by_version(
                    skill_id, "2"
                )
                release = await evolution_session.get(EvolutionSkillRelease, promoted["deployment_id"])
                assert restored is not None
                assert (restored.version, restored.system_prompt, restored.parameters) == (
                    "1",
                    "baseline frozen prompt",
                    {"temperature": 0},
                )
                assert retired_candidate is not None and retired_candidate.status == "retired"
                assert skill_config_hash(restored) == release_body["baseline_config_hash"]
                assert skill_config_hash(retired_candidate) == release_body["candidate_config_hash"]
                assert release is not None and release.state == "rolled_back"

            audit_rows = (
                await control_session.scalars(
                    select(AuditEventTable).where(
                        AuditEventTable.target_id == proposal_id,
                        AuditEventTable.action == "evolution.release_applied",
                    )
                )
            ).all()
            assert len(audit_rows) == 4
            assert [row.detail for row in audit_rows if row.detail.get("state") == "canary"] == [canary]
            assert all(row.detail.get("deployment_id") == shadow["deployment_id"] for row in audit_rows)
            deployment = await control_session.scalar(
                select(EvolutionDeploymentTable).where(
                    EvolutionDeploymentTable.deployment_id == shadow["deployment_id"]
                )
            )
            assert deployment is not None
            assert deployment.state == "rolled_back"
            assert deployment.evaluation_report_id == report.evaluation_report_id
            requested = await control_session.scalar(
                select(AuditEventTable).where(
                    AuditEventTable.target_id == proposal_id,
                    AuditEventTable.action == "evolution.release_requested",
                ).order_by(AuditEventTable.created_at.desc())
            )
            assert requested is not None
            assert requested.detail["evaluation_report_id"] == report.evaluation_report_id
            assert lookup_transactions == [False] * 5
