"""Check the Lean models against observed Python decisions and slot boundaries."""

import asyncio
import json
import re
import subprocess
from collections import Counter
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from itertools import product
from math import isfinite, lcm
from pathlib import Path
from types import SimpleNamespace

import httpx
from sqlalchemy import null
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agents.chat_agent.core.domain.conversation import ConversationTranscript
from agents.qa_agent.tests.unit import test_acceptance_run_aggregate as qa
from agents.requirement_manager.adapters.delivery_context import HttpDeliveryContextVerifier
from shared.app.native_executor import NativeExecutorUseCase
from shared.control_plane.budget_guard import BudgetExceededError, BudgetGuard, BudgetHoldConflict
from shared.control_plane.budget_guard_store import SqlAlchemyControlPlaneBudgetGuardStore
from shared.control_plane.budget_store import SqlAlchemyControlPlaneBudgetStore
from shared.control_plane.domain.agent_wakeup_adapter import heartbeat_slot
from shared.control_plane.domain.execution_policy import ExecutionDenied
from shared.control_plane.domain.outcome_acceptance import validate_outcome
from shared.control_plane.event_outbox_store import SqlAlchemyControlPlaneEventOutboxStore
from shared.control_plane.models import (
    AgentRun,
    AgentRunStatus,
    Artifact,
    BudgetPeriod,
    BudgetPolicy,
    BudgetScope,
    CompanyContext,
    WorkItem,
    WorkItemStatus,
)
from shared.control_plane.run_evidence_store import SqlAlchemyControlPlaneRunEvidenceStore
from shared.control_plane.tables import (
    BudgetUsageTable,
    ControlPlaneEventOutboxTable,
    control_plane_metadata,
)
from shared.control_plane.tests import test_agent_run_aggregate as agent
from shared.control_plane.tests import test_approval_request_aggregate as approval
from shared.core.native_executor import NativeExecutorError, request_digest
from shared.evolution.trace_collector import trace_input_owned_by
from shared.infra.native_executor_store import SqlAlchemyNativeExecutorLedger, executor_ledger_table
from shared.integrations.feishu.client import _response_succeeded
from shared.protocols.executor import ExecutorRequest
from tests.control_plane import test_audit_event_store as audit
from tests.control_plane import test_outcome_acceptance as outcome
from tests.unit.test_delivery_handoff import _command

PROOFS = Path(__file__).resolve().parents[1] / "proofs"


def state(status):
    return "." + status.value.replace("timed_out", "timedOut")


def transitions(model, statuses, build, record, denied):
    for before, target in product(statuses, repeat=2):
        aggregate = build(record(before))
        try:
            aggregate.transition_to(target)
        except denied:
            result = ".denied"
            assert aggregate.status == before and not aggregate.pull_events()
        else:
            assert aggregate.status == target
            events = [(e.from_status, e.to_status) for e in aggregate.pull_events()]
            assert events == ([] if before == target else [(before, target)])
            result = ".unchanged" if before == target else f".advanced {state(target)} true"
        yield f"example : Cell.Review.{model} {state(before)} {state(target)} = {result} := rfl"


def feishu_response_cases():
    statuses = (199, 200, 201, 299, 300, 500, -200, 200.0, "200", False, None)
    codes = (0, 1, -1, False, 0.0, "0", None)
    for status, code in product(statuses, codes):
        raw = SimpleNamespace() if status is None else SimpleNamespace(status_code=status)
        response = SimpleNamespace(raw=raw)
        if code is not None:
            response.code = code
        lean_status = f"(some ({status}))" if type(status) is int else "none"
        lean_code = f"(some ({code}))" if type(code) is int else "none"
        observed = str(_response_succeeded(response)).lower()
        yield f"example : Cell.Delivery.feishuResponseSucceeded {lean_status} {lean_code} = {observed} := rfl"
    observed = str(_response_succeeded(SimpleNamespace(code=0))).lower()
    yield f"example : Cell.Delivery.feishuResponseSucceeded none (some 0) = {observed} := rfl"


async def delivery_context_cases():
    command = _command()
    companies = (command.company_id, "cmp_other")
    goals = (command.goal_id, "goal_other")
    work_items = (command.work_item_id, "work_other")
    statuses = (*WorkItemStatus, "done", "unknown")
    requested = ", ".join(map(json.dumps, (command.company_id, command.goal_id, command.work_item_id)))
    cases = []
    for goal_company, goal_id, work_company, work_goal, work_id, status in product(
        companies, goals, companies, goals, work_items, statuses
    ):
        replies = {
            f"/api/v1/control-plane/goals/{command.goal_id}": {
                "company_id": goal_company,
                "goal_id": goal_id,
            },
            f"/api/v1/control-plane/work-items/{command.work_item_id}": {
                "company_id": work_company,
                "goal_id": work_goal,
                "work_item_id": work_id,
                "status": status,
            },
        }

        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=replies[request.url.path])

        verifier = HttpDeliveryContextVerifier(
            "http://control-plane.test", authorization="test", transport=httpx.MockTransport(respond)
        )
        try:
            await verifier.verify(command)
        except ValueError as exc:
            assert str(exc) == "delivery_context_mismatch"
            observed = "false"
        else:
            observed = "true"
        goal = ", ".join(map(json.dumps, (goal_company, goal_id)))
        work = ", ".join(map(json.dumps, (work_company, work_goal, work_id)))
        cases.append(
            f"example : decide (Cell.DeliveryContext.resolve ⟨{goal}⟩ "
            f"⟨⟨{work}⟩, {json.dumps(status)}⟩ = some ⟨{requested}⟩) = {observed} := by decide"
        )
    return cases


def review_cases():
    yield from transitions(
        "approvalDecision",
        approval.ApprovalStatus,
        approval.ApprovalRequest.from_record,
        approval._make_record,
        approval.InvalidApprovalTransitionError,
    )
    yield from transitions(
        "agentRunDecision",
        agent.AgentRunStatus,
        agent.AgentRun.from_record,
        agent._make_record,
        agent.InvalidAgentRunTransitionError,
    )
    for before in qa.AcceptanceRunStatus:
        for inputs in [None, *product([True, False], repeat=2)]:
            run = qa.AcceptanceRun.request(
                run_id=qa.AcceptanceRunId("qarun_probe"),
                agent_name="qa_agent",
                commit_sha=None,
                mr_iid=None,
                gitlab_project_id=None,
                trigger="api",
                level="l0",
            )
            run.status = before
            command = ".start"
            try:
                if inputs is None:
                    run.start()
                else:
                    valid, prepared = inputs
                    command = f"(.complete {valid} {prepared})".lower()
                    run.record_completion(
                        summary=qa._summary(),
                        duration_seconds=1 if valid else -1,
                        findings=[] if prepared else [qa.UnreadableMapping(value=1)],
                        report_markdown=None,
                    )
            except (qa.InvalidAcceptanceRunError, qa.EventCopyError):
                assert run.status == before and not run.pull_events()
                result = ".denied"
            else:
                events = run.pull_events()
                assert len(events) == int(inputs is not None)
                result = f".advanced {state(run.status)} {str(bool(events)).lower()}"
            yield f"example : Cell.Review.qaDecision {state(before)} {command} = {result} := rfl"
    yield from outcome_cases()


def outcome_cases():
    work = WorkItem(company_id="company", title="Review")
    run = AgentRun(
        company_id=work.company_id,
        work_item_id=work.work_item_id,
        agent_id="agent",
        status=AgentRunStatus.SUCCEEDED,
    )
    artifact = Artifact(
        company_id=work.company_id,
        work_item_id=work.work_item_id,
        run_id=run.run_id,
        title="Report",
        uri="artifact://report",
        content_hash="digest",
    )
    evidence = [
        ({}, ".absent, .absent, .absent"),
        ({"summary": " "}, ".text false, .absent, .absent"),
        ({"summary": "done"}, ".text true, .absent, .absent"),
        ({"response": {"count": 0}}, ".absent, .object true, .absent"),
        ({"artifact_references": [0, "a"]}, ".absent, .absent, .array [.other, .text true]"),
    ]
    closed_statuses = {WorkItemStatus.COMPLETED, WorkItemStatus.FAILED, WorkItemStatus.CANCELLED}
    for adapter, verdict, status, replay, (fields, model) in product(
        ("http", "process"), ("accepted", "rejected"), WorkItemStatus, (True, False), evidence
    ):
        work.status = status
        closed = status in closed_statuses
        output = {"status": "ok", "adapter": adapter, "cost_is_estimate": False, **fields}
        run.output_events = [{"payload": {"output": output}}]
        try:
            validate_outcome(work, run, artifact, reason="Review", verdict=verdict, replay=replay)
        except ExecutionDenied:
            allowed = False
        else:
            allowed = True
        yield (
            "open Cell.Review in example (proof : NativeProof) : "
            f"outcomeAllowed ⟨.{verdict}, true, {str(closed).lower()}, {str(replay).lower()}, "
            f"true, true, true, some ⟨true, .ok, .{adapter}, true, {model}⟩, none, proof⟩ "
            f"= {str(allowed).lower()} := rfl"
        )


def heartbeat_cases():
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    for interval in (60, 300, 301):
        for now in (-interval - 1, -interval, -1, 0, interval - 1, interval, interval + 1):
            key, payload = heartbeat_slot("ops", interval, epoch + timedelta(seconds=now))
            start = (datetime.fromisoformat(payload["scheduled_at"]) - epoch) // timedelta(
                seconds=1
            )
            assert key == f"heartbeat:ops:{interval}:{start}"
            yield f"example : Cell.Heartbeat.start {interval} ({now}) = {start} := by decide"


def ownership_cases():
    claims = {
        ".missing": {},
        ".malformed": {"company_id": 1},
        '(.supplied "a")': {"company_id": "a"},
        '(.supplied "b")': {"company_id": "b"},
    }
    for top, nested, stamp in product(claims, claims, (True, False)):
        payload = {**claims[top], "metadata": claims[nested].copy()}
        allowed = trace_input_owned_by({"payload": payload}, "a", stamp_missing=stamp)
        yield (
            f"example : Cell.Evaluation.ownershipAllowed true true {str(stamp).lower()} "
            f'"a" {top} {nested} = {str(allowed).lower()} := by decide'
        )


def transcript_cases():
    def width(value):
        return len(json.dumps(value, ensure_ascii=False).encode())

    messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "next"},
        {"role": "user", "content": [{"type": "tool_result"}]},
        {"role": "user", "content": "\u2603"},
    ]
    rows = [
        f"⟨{width(m)}, {orphan}⟩"
        for m, orphan in zip(messages, ("false", "true", "true", "false"), strict=True)
    ]
    for offset in range(len(rows)):
        for limit in (width(messages[offset:]), width(messages[offset:]) - 1):
            kept = ConversationTranscript("probe", messages).trim_to_serialized_size(limit).messages
            assert kept and kept == messages[-len(kept) :]
            yield (
                f"open Cell.Transcript in example : let xs : List Message := [{', '.join(rows)}]; "
                f"clean (fast {limit} (size xs) xs) = [{', '.join(rows[-len(kept) :])}] := by decide"
            )


async def latest_run_cases(session):
    work, run, artifact = await outcome._seed_reviewable(
        session, output={"report": "ok"}, run_id="run_2"
    )
    stores = outcome.ControlPlaneStores(session)
    scope = dict(company_id=work.company_id, work_item_id=work.work_item_id, actor_id="reviewer")
    await stores.outcomes.review(
        **scope, artifact_id=artifact.artifact_id, verdict="accepted", reason="OK"
    )
    cases = []
    for offset, other_id in product((-1, 0, 1), (1, 3)):
        savepoint = await session.begin_nested()
        try:
            await stores.agent_runs.create_agent_run(
                run.model_copy(
                    update={
                        "run_id": f"run_{other_id}",
                        "started_at": run.started_at + timedelta(seconds=offset),
                    }
                )
            )
            try:
                closed = await outcome.close_work_item(
                    stores.work_items, **scope, status=outcome.WorkItemStatus.COMPLETED
                )
            except outcome.ExecutionDenied as error:
                assert error.reason == "accepted_artifact_required"
                accepted = "false"
            else:
                assert closed.status == outcome.WorkItemStatus.COMPLETED
                accepted = "true"
            ordered = sorted([(1, 2), (1 + offset, other_id)], reverse=True)
            rows = ", ".join(f"⟨(1, 1), true, 0, {time}, {key}⟩" for time, key in ordered)
            cases.append(
                "open Cell.Evidence in example : "
                f"((latest (1, 1) 0 [{rows}]).map Row.id == some 2) = {accepted} := by decide"
            )
        finally:
            await savepoint.rollback()
    return cases


async def reviewed_closure_cases(session):
    work, run, artifact = await outcome._seed_reviewable(
        session,
        company_id="cmp_reviewed_closure",
        run_id="run_reviewed_closure",
        output={"report": "ok"},
    )
    stores = outcome.ControlPlaneStores(session)
    target = dict(company_id=work.company_id, work_item_id=work.work_item_id)
    scope = dict(**target, actor_id="reviewer")
    receipt_ids = {}
    steps = []
    cases = []

    def receipt(receipt_id):
        return "none" if receipt_id is None else f"(some {receipt_ids[receipt_id]})"

    async def current_work():
        current = await stores.work_items.get_work_item(work.work_item_id)
        assert current is not None
        return current

    async def review(reason, verdict="accepted"):
        result = await stores.outcomes.review(
            **scope, artifact_id=artifact.artifact_id, verdict=verdict, reason=reason
        )
        return result["acceptance"]["acceptance_id"]

    async def compare_pointer(step):
        steps.append(step)
        current = receipt((await current_work()).metadata.get("acceptance_id"))
        cases.append(
            "open Cell.Evidence in example : "
            f"receiptAfter none [{', '.join(steps)}] = {current} := by decide"
        )

    async def closure_audits():
        return {
            row.audit_event_id: row.detail
            for row in await stores.audit_events.list_audit_events(**target)
            if row.detail.get("command") == "close"
        }

    async def compare_close(expected, evidence_valid):
        before = await current_work()
        current = receipt(before.metadata.get("acceptance_id"))
        completed = before.status == WorkItemStatus.COMPLETED
        audits = await closure_audits()
        precondition = {} if expected is None else {"expected_acceptance_id": expected}
        try:
            await outcome.close_work_item(
                stores.work_items, **scope, **precondition, status=WorkItemStatus.COMPLETED
            )
        except ExecutionDenied as error:
            assert error.status_code == 409
            result = {"acceptance_changed": ".changed", "accepted_artifact_required": ".invalid"}[
                error.reason
            ]
        else:
            result = ".ok"
        after = await current_work()
        assert after.status in (before.status, WorkItemStatus.COMPLETED)
        assert after.metadata == before.metadata
        after_audits = await closure_audits()
        assert all(after_audits.get(key) == detail for key, detail in audits.items())
        new_audits = after_audits.keys() - audits.keys()
        audited = "none"
        if new_audits:
            (key,) = new_audits
            audited = receipt(after_audits[key]["acceptance_id"])
            assert audited != "none"
        cases.append(
            "open Cell.Evidence in example : "
            f"closeReceipt {current} {receipt(expected)} {str(completed).lower()} "
            f"{str(evidence_valid).lower()} = "
            f"({result}, {str(after.status == WorkItemStatus.COMPLETED).lower()}, {audited}) "
            ":= by decide"
        )

    a = await review("Read the report.")
    receipt_ids[a] = 1
    await compare_pointer(".accept 1")
    assert await review("Read the report.") == a
    await compare_pointer(".retain")
    b = await review("Checked the source data.")
    assert a != b
    receipt_ids[b] = 2
    await compare_pointer(".accept 2")
    savepoint = await session.begin_nested()
    try:
        assert await review("Provisional review.") not in receipt_ids
    finally:
        await savepoint.rollback()
    await compare_pointer(".retain")

    async def supersede_run():
        await stores.agent_runs.create_agent_run(
            run.model_copy(
                update={
                    "run_id": "run_after_reviewed_closure",
                    "started_at": run.started_at + timedelta(seconds=1),
                }
            )
        )

    for evidence_valid, expected in product((True, False), (a, None, b)):
        savepoint = await session.begin_nested()
        try:
            if not evidence_valid:
                await supersede_run()
            await compare_close(expected, evidence_valid)
            if evidence_valid and expected == b:
                await compare_close(a, True)
                await compare_close(b, True)
                await supersede_run()
                await compare_close(a, False)
                await compare_close(b, False)
        finally:
            await savepoint.rollback()

    await review("The report needs a second review.", verdict="rejected")
    await compare_pointer(".reject")
    await compare_close(b, False)
    await compare_close(None, False)
    return cases


async def audit_cases(session):
    stores = outcome.ControlPlaneStores(session)
    company = await stores.companies.create_company(audit.CompanyContext(name="Usage"))
    cases = []
    for attempts in product(product((False, True), repeat=2), repeat=2):
        savepoint = await session.begin_nested()
        steps = []
        for i, (valid, committed) in enumerate(attempts, 1):
            steps.append(f"⟨{i}, {valid}, {committed}⟩".lower())
            event = audit._usage_audit(company.company_id)
            event.audit_event_id = str(i)
            if not valid:
                event.target_id = "unrelated"
            transaction = await session.begin_nested()
            try:
                await stores.audit_events.append_audit_event(event)
            except ValueError as error:
                assert not valid and str(error) == "budget domain event does not match its audit record"
            if committed:
                await transaction.commit()
            else:
                await transaction.rollback()
        rows = await stores.audit_events.list_audit_events(company_id=company.company_id)
        pending = await SqlAlchemyControlPlaneEventOutboxStore(session).list_pending()
        ids = [int(row.audit_event_id) for row in rows]
        links = [int(row.correlation_id) for row in pending]
        cases.append(
            f"open Cell.Delivery in example : auditRows false [{', '.join(steps)}] "
            f"= ({ids}, {links}) := by decide"
        )
        await savepoint.rollback()
    return cases


async def ledger_cases():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(control_plane_metadata.create_all)
        async with AsyncSession(engine) as session:
            evidence = SqlAlchemyControlPlaneRunEvidenceStore(session)
            scope = dict(company_id="1", run_id="1")
            rows = []
            for i, owner, run in [(4, 2, 1), (3, 1, 2), (2, 1, 1), (1, 1, 1)]:
                session.add(
                    BudgetUsageTable(
                        usage_id=str(i),
                        company_id=str(owner),
                        run_id=str(run),
                        budget_id="b",
                        model="probe",
                        cost_usd=1,
                        created_at=datetime(2026, 1, 1, tzinfo=UTC),
                    )
                )
                rows.append(f"⟨({owner}, {run}), true, 1, 0, {i}⟩")
            with session.no_autoflush:
                assert not (await evidence.list_run_evidence_ids(**scope)).budget_usage
            ids = (await evidence.list_run_evidence_ids(**scope)).budget_usage
            pages = [
                "open Cell.Evidence in example : "
                f"(page (1, 1) 0 [{', '.join(rows)}]).map Row.id = {list(map(int, ids))} := by decide"
            ]

            store = SqlAlchemyControlPlaneEventOutboxStore(session)
            receipts = await audit_cases(session)
            for i, sequence in enumerate(product((True, False), repeat=3)):
                row = ControlPlaneEventOutboxTable(
                    event_id=str(i), event_type="test", source_agent="ops", payload={}
                )
                session.add(row)
                updates = []
                for published in sequence:
                    if published:
                        await store.mark_published(row.event_id)
                        updates.append(".publication 1")
                    else:
                        await store.mark_failed(row.event_id, "failed")
                        updates.append(".failure .publishRaised")
                await session.refresh(row)
                if row.status == "published":
                    assert row.published_at and row.last_error is None
                    expected = f".published {row.attempts} 1"
                else:
                    assert row.status == "pending" and row.last_error == "failed"
                    expected = f".pending {row.attempts} (some .publishRaised)"
                receipts.append(
                    "open Cell.Delivery in example : applyReceipts (.pending 0 none) "
                    f"[{', '.join(updates)}] = {expected} := by decide"
                )
            pages.extend(await latest_run_cases(session))
            pages.extend(await reviewed_closure_cases(session))
            return pages, receipts
    finally:
        await engine.dispose()


async def native_receipt_cases():
    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine)
    table = executor_ledger_table("executor_requests")
    ledger = SqlAlchemyNativeExecutorLedger(sessions, table)
    command = ExecutorRequest(
        schema_version="1.0", company_id="1", agent_id="probe", run_id="1",
        action="ingest", input={}, max_cost_usd=0,
    )
    changed = command.model_copy(update={"input": {"revision": 2}})
    digests = {request_digest(command): 1, request_digest(changed): 2}
    assert len(digests) == 2
    invocation_count = 0
    first_response_json = None
    cases = []

    async def handler(_):
        nonlocal invocation_count
        invocation_count += 1
        return {"invocation": invocation_count}

    receiver = NativeExecutorUseCase(
        ledger, handler, runtime_id="probe", company_id="1", allowed_actions=frozenset({"ingest"}),
    )

    async def compare(request, row):
        nonlocal first_response_json
        before = invocation_count
        digest = digests[request_digest(request)]
        try:
            response = await receiver.execute(request, command.run_id)
        except NativeExecutorError as error:
            observed = {
                ("executor_effects_uncertain", 503): ".effectsUncertain",
                ("executor_request_conflict", 409): ".conflictingReceipt",
                ("executor_request_conflict", 503): ".conflictingIntent",
            }[error.code, error.status_code]
        else:
            response_json = json.dumps(response.model_dump(mode="json"), sort_keys=True)
            if invocation_count > before:
                marker = response.output["native_result"]["invocation"]
                assert type(marker) is int and marker == invocation_count
                if first_response_json is None:
                    first_response_json = response_json
                observed = ".eligible"
            else:
                assert response_json == first_response_json
                observed = ".replay 1"
        assert invocation_count - before == int(observed == ".eligible")
        cases.append(
            f"open Cell.Delivery in example : nativeAdmission 1 1 1 ⟨1, {digest}⟩ {row} "
            f"= {observed} := by decide"
        )

    try:
        await ledger.initialize()
        await compare(command, "none")
        await compare(command, "(some ⟨⟨1, 1⟩, .completed (some 1)⟩)")
        row = table.c.run_id == command.run_id
        async with sessions.begin() as session:
            await session.execute(table.update().where(row).values(response=null()))
        missing_response = "(some ⟨⟨1, 1⟩, .completed none⟩)"
        await compare(command, missing_response)
        await compare(changed, missing_response)
        assert invocation_count == 1
        async with sessions.begin() as session:
            await session.execute(table.delete().where(row))
        await compare(command, "none")
        assert invocation_count == 2
        return cases
    finally:
        await engine.dispose()


async def budget_cases():
    scenarios = [
        ((0.1, 0.1), 0.4, (("a", 0.2), ("a", 0.01), ("b", 0.01))),
        ((), 0.3, (("a", 0.2), ("b", 0.2), ("b", 0.1), ("c", 0.0))),
        ((0.3, 1e-17), 0.4, (("a", 0.1), ("a", 0.0))),
        ((1.0, 5e-324), 1.0, (("a", 0.0),)),
        ((1e308,), 1e308, (("a", 1e308),)),
    ]
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(control_plane_metadata.create_all)
        cases = []
        async with AsyncSession(engine) as session:
            store = SqlAlchemyControlPlaneBudgetGuardStore(session)
            budgets = SqlAlchemyControlPlaneBudgetStore(session)
            guard = BudgetGuard(store)
            for charges, cap, requests in scenarios:
                company = await budgets.create_company(CompanyContext(name="Lean budget"))
                scope = {
                    "company_id": company.company_id,
                    "scope": BudgetScope.COMPANY,
                    "period": BudgetPeriod.DAILY,
                }
                policy = await budgets.create_budget_policy(BudgetPolicy(**scope, limit_usd=cap))
                for charge in charges:
                    await guard.record_usage(
                        company_id=company.company_id,
                        budget_id=policy.budget_id,
                        cost_usd=charge,
                        model="probe",
                    )
                await session.commit()
                inputs = (cap, *charges, *(estimate for _, estimate in requests))
                scale = lcm(*(Fraction(str(amount)).denominator for amount in inputs))

                def ticks(amount):
                    value = Fraction(str(amount)) * scale
                    assert value.denominator == 1
                    return value.numerator

                groups = ", ".join(
                    f"({ticks(charge)}, {count})" for charge, count in Counter(charges).items()
                )
                charged = ticks((await store.get_budget_usage_amount(policy.budget_id)).usd)
                cases.append(f"example : Cell.Evaluation.groupedTicks [{groups}] = {charged} := rfl")
                ledger = f"Cell.Evaluation.committed {ticks(cap)} {charged} []"
                prefix = []
                for attempt, estimate in requests:
                    request = f'("{attempt}", {ticks(estimate)})'
                    history = f"{ledger} [{', '.join(prefix)}]"
                    total = f"{charged} + Cell.Evaluation.outstanding ({history}) + {ticks(estimate)}"
                    try:
                        decision = await guard.check(**scope, estimated_cost_usd=estimate)
                    except ValueError as error:
                        assert "must fit a finite float" in str(error)
                        cases.append(
                            f"example : Cell.Evaluation.largestBinary64 * {scale} < {total} := by decide"
                        )
                    else:
                        assert isfinite(decision.estimated_total_usd)
                        cases.append(
                            f"example : decide ({total} ≤ {ticks(cap)}) = "
                            f"{str(decision.allowed).lower()} := by decide"
                        )
                    try:
                        hold = await guard.reserve(
                            **scope,
                            attempt_id=f"{company.company_id}.{attempt}",
                            source_agent_id="probe",
                            model="probe",
                            estimated_cost_usd=estimate,
                        )
                    except BudgetHoldConflict:
                        observed = ".conflict"
                        await session.rollback()
                    except BudgetExceededError as error:
                        assert str(error) == "budget_exceeded"
                        observed = ".exceeds"
                        await session.rollback()
                    else:
                        assert hold is not None
                        observed = ".admitted"
                        await session.commit()
                    cases.append(
                        f"example : Cell.Evaluation.reserve {ticks(cap)} {charged} "
                        f"({history}) {request} = {observed} := by decide"
                    )
                    prefix.append(request)
                    held = ticks((await store.get_outstanding_budget_amount(policy.budget_id)).usd)
                    cases.append(
                        f"example : Cell.Evaluation.outstanding ({ledger} [{', '.join(prefix)}]) "
                        f"= {held} := by decide"
                    )
        return cases
    finally:
        await engine.dispose()


def check(module, cases):
    source = (PROOFS / f"{module}.lean").read_text()
    names = re.findall(r"^theorem (\w+)", source, re.MULTILINE)
    queries = [f"#print axioms Cell.{module}.{name}" for name in names]
    result = subprocess.run(
        ["lean", "-j1", "-DElab.async=false", "-DwarningAsError=true", "--stdin"],
        cwd=PROOFS,
        text=True,
        input="\n".join([source, *cases, *queries]),
        stdout=subprocess.PIPE,
    )
    if result.returncode:
        raise SystemExit(f"{module}.lean\n{result.stdout}")
    reports = re.sub(r"\n +", " ", result.stdout).splitlines()
    if not names or len(reports) != len(names):
        raise SystemExit(f"Missing axiom reports for {module}.lean\n{result.stdout}")
    for name, report in zip(names, reports, strict=True):
        prefix = f"'Cell.{module}.{name}' "
        if report == prefix + "does not depend on any axioms":
            continue
        match = re.fullmatch(re.escape(prefix) + r"depends on axioms: \[(.*)\]", report)
        if not match or set(match[1].split(", ")) - {"propext", "Classical.choice", "Quot.sound"}:
            raise SystemExit(f"Unexpected axiom report for {name}: {report}")
    print(f"{module}: {len(names)} theorems, {len(cases)} Python comparisons", flush=True)


if __name__ == "__main__":
    pages, receipts = asyncio.run(ledger_cases())
    check("Evidence", pages)
    check("Delivery", [*receipts, *feishu_response_cases(), *asyncio.run(native_receipt_cases())])
    check("DeliveryContext", asyncio.run(delivery_context_cases()))
    check("Transcript", list(transcript_cases()))
    check("Evaluation", [*ownership_cases(), *asyncio.run(budget_cases())])
    check("Review", list(review_cases()))
    check("Heartbeat", list(heartbeat_cases()))
