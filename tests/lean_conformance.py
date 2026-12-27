"""Check the Lean models against observed Python decisions and slot boundaries."""

import asyncio
import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from agents.chat_agent.core.domain.conversation import ConversationTranscript
from agents.qa_agent.tests.unit import test_acceptance_run_aggregate as qa
from shared.control_plane.domain.agent_wakeup_adapter import heartbeat_slot
from shared.control_plane.domain.execution_policy import ExecutionDenied
from shared.control_plane.domain.outcome_acceptance import validate_outcome
from shared.control_plane.event_outbox_store import SqlAlchemyControlPlaneEventOutboxStore
from shared.control_plane.models import AgentRun, AgentRunStatus, Artifact, WorkItem, WorkItemStatus
from shared.control_plane.run_evidence_store import SqlAlchemyControlPlaneRunEvidenceStore
from shared.control_plane.tables import (
    BudgetUsageTable,
    ControlPlaneEventOutboxTable,
    control_plane_metadata,
)
from shared.control_plane.tests import test_agent_run_aggregate as agent
from shared.control_plane.tests import test_approval_request_aggregate as approval
from shared.evolution.trace_collector import trace_input_owned_by
from tests.control_plane import test_outcome_acceptance as outcome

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
    for adapter, verdict, closed, replay, (fields, model) in product(
        ("http", "process"), ("accepted", "rejected"), (True, False), (True, False), evidence
    ):
        work.status = WorkItemStatus.COMPLETED if closed else WorkItemStatus.BLOCKED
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
            receipts = []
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
            return pages, receipts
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
    check("Delivery", receipts)
    check("Transcript", list(transcript_cases()))
    check("Evaluation", list(ownership_cases()))
    check("Review", list(review_cases()))
    check("Heartbeat", list(heartbeat_cases()))
