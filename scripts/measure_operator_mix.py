"""Run and verify a local operator mix with synthetic data."""

import argparse
import asyncio
import json
import math
import os
import re
import secrets
import signal
from asyncio import create_subprocess_exec
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext, suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Any, TypeVar
from unittest.mock import patch

import httpx
import uvicorn
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from scripts.measure_control_plane_commands import AUTH, _loopback_listener
from shared.control_plane.execution_models import ExecutionLeaseTable, ExecutionReservationTable
from shared.control_plane.models import Goal, GoalStatus, WorkItem
from shared.control_plane.outcome_models import OutcomeAcceptanceTable
from shared.control_plane.run_evidence import hash_evidence
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import (
    AgentRunTable,
    ApprovalRequestTable,
    ArtifactTable,
    AuditEventTable,
    BudgetHoldTable,
    BudgetPolicyTable,
    BudgetUsageTable,
    WorkItemTable,
)

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
COMPANY = "cmp_roadmap_browser"
GOAL = "g_browser"
AGENT = "dev-browser"
OPERATOR = "browser-operator"
CEILING = Decimal("0.10")
OUTCOME_FIELDS = ("last_outcome_review_id", "acceptance_id", "accepted_artifact_id")
SCENARIO_STATUS = {
    "accepted": "completed",
    "timeout_replay": "completed",
    "approval_denied": "awaiting_approval",
    "budget_denied": "awaiting_approval",
    "cross_company_denied": "ready",
}

Row = TypeVar("Row")


def _take(
    rows: list[Row], label: str, *, detail: dict[str, object] | None = None, **fields: object
) -> Row:
    """Remove the only row that matches the expected fields."""
    matches = [
        row for row in rows
        if all(getattr(row, key) == value for key, value in fields.items())
        and all(getattr(row, "detail").get(key) == value for key, value in (detail or {}).items())
    ]
    assert len(matches) == 1, f"Expected one {label}"
    row = matches[0]
    rows.remove(row)
    return row


async def verify(session: AsyncSession, *, rounds: int, wide: bool) -> None:
    """Check all rounds, including warmup, in the caller's fresh session."""
    assert rounds in (2, 7), "Expected smoke or full batch with warmup"

    async def scan(table: type[Row]) -> list[Row]:
        return list(await session.scalars(select(table)))

    works = await scan(WorkItemTable)
    approvals = await scan(ApprovalRequestTable)
    runs = await scan(AgentRunTable)
    leases = await scan(ExecutionLeaseTable)
    reservations = await scan(ExecutionReservationTable)
    usage = await scan(BudgetUsageTable)
    artifacts = await scan(ArtifactTable)
    acceptances = await scan(OutcomeAcceptanceTable)
    policies = await scan(BudgetPolicyTable)
    audits = await scan(AuditEventTable)
    assert not await scan(BudgetHoldTable), "Unexpected budget holds"

    def audit(
        action: str, target_type: str, target_id: str,
        *, detail: dict[str, object] | None = None, **fields: object,
    ) -> AuditEventTable:
        return _take(
            audits, action, company_id=COMPANY, action=action,
            target_type=target_type, target_id=target_id, detail=detail, **fields,
        )

    company_budget = _take(
        policies, "company budget", company_id=COMPANY, scope="company", scope_id=None,
        period="total", status="active", limit_usd=10,
    )
    budget_id = company_budget.budget_id
    expected_queue = {f"work_fixture_{index:03d}" for index in range(100)} if wide else set()
    queued = [work for work in works if work.status == "queued"]
    assert {work.work_item_id for work in queued} == expected_queue, "Unexpected queued work"
    for work in queued:
        assert (work.company_id, work.goal_id) == (COMPANY, GOAL), "Unexpected queued work scope"
        assert not any(key in work.metadata_json for key in OUTCOME_FIELDS), "Queued work has an outcome"
        works.remove(work)

    keys: set[str] = set()
    for round_index in range(rounds):
        for scenario, status in SCENARIO_STATUS.items():
            work = _take(
                works, f"{scenario} work item in round {round_index}",
                title=f"Operator mix {round_index} {scenario}",
                company_id=COMPANY, goal_id=GOAL, status=status,
                owner_agent_id=AGENT, owner_user_id=None, approval_required=True,
            )
            work_id = work.work_item_id
            resource = f"work:{work_id}"
            audit("work_item.created", "work_item", work_id, work_item_id=work_id)
            if status != "completed":
                assert not any(key in work.metadata_json for key in OUTCOME_FIELDS), (
                    "Refused work has an outcome"
                )
            if scenario == "cross_company_denied":
                continue

            rejected = scenario == "approval_denied"
            approval_status = "rejected" if rejected else "approved"
            approval = _take(
                approvals, "execution approval", work_item_id=work_id, company_id=COMPANY,
                goal_id=GOAL, requested_by=OPERATOR, resolved_by=OPERATOR,
                source_agent_id=AGENT, status=approval_status, affected_resources=[resource],
            )
            approval_meta = approval.metadata_json
            key = approval_meta.get("execution_key")
            digest = approval_meta.get("execution_intent_hash")
            assert isinstance(key, str) and key.strip() and key not in keys, "Invalid execution key"
            assert isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest), (
                "Invalid execution intent hash"
            )
            keys.add(key)
            assert approval_meta.get("execution_namespace") == "work_item_run", (
                "Unexpected execution namespace"
            )
            assert approval_meta.get("execution_work_owner") == {
                "owner_agent_id": AGENT, "owner_user_id": None,
            }, "Unexpected reviewed work owner"
            assert Decimal(str(approval_meta.get("cost_ceiling_usd"))) == CEILING, (
                "Unexpected approved cost ceiling"
            )
            audit(
                "approval.rejected" if rejected else "approval.granted", "approval",
                approval.approval_id, actor_id=OPERATOR, work_item_id=work_id, run_id=None,
                detail={"status": approval_status},
            )
            audit("work_item.updated", "work_item", work_id, actor_id=OPERATOR,
                  work_item_id=work_id, detail={"status": "awaiting_approval"})
            audit("execution.approval_required", "execution", resource, actor_id=OPERATOR,
                  detail={"intent_hash": digest})
            audit("execution.denied", "execution", resource, actor_id=OPERATOR,
                  detail={"reason": "execution_approval_required", "external_dispatch": False})

            if scenario == "budget_denied":
                policy = _take(
                    policies, "work budget", company_id=COMPANY, scope="work_item",
                    scope_id=work_id, period="total", status="active", limit_usd=0.01,
                )
                audit("budget_policy.created", "budget_policy", policy.budget_id,
                      detail={"scope_id": work_id})
                audit("execution.denied", "execution", resource, actor_id=OPERATOR,
                      detail={"reason": "execution_budget_exceeded", "external_dispatch": False})
            if status != "completed":
                assert approval.run_id is None and "consumed_execution_id" not in approval_meta, (
                    "Refused work consumed an approval"
                )
                continue

            run = _take(
                runs, "succeeded run", work_item_id=work_id, company_id=COMPANY, goal_id=GOAL,
                run_id=approval.run_id, agent_id=AGENT, status="succeeded",
                cost_usd=0.02, input_tokens=0, output_tokens=0,
            )
            run_id = run.run_id
            payload = (run.input_event or {}).get("payload") or {}
            recorded_work = (payload.get("input") or {}).get("work_item") or {}
            assert (
                payload.get("actor_id"), recorded_work.get("work_item_id"),
                recorded_work.get("owner_agent_id"), recorded_work.get("owner_user_id"),
            ) == (OPERATOR, work_id, AGENT, None), "Unexpected run actor or recorded work owner"
            execution_id = approval_meta.get("consumed_execution_id")
            _take(
                leases, "succeeded execution lease", execution_id=execution_id,
                resource_id=resource, company_id=COMPANY, run_id=run_id,
                state="succeeded", intent_hash=digest,
            )
            _take(
                reservations, "settled reservation", execution_id=execution_id,
                budget_id=budget_id, state="settled", amount_usd=CEILING,
            )
            charge = _take(
                usage, "executor charge", company_id=COMPANY, run_id=run_id, budget_id=budget_id,
                model="executor", cost_usd=0.02, input_tokens=0, output_tokens=0,
            )
            assert charge.metadata_json == {
                "execution_id": execution_id, "failed_attempt": False, "charged_ceiling": False,
            }, "Unexpected executor charge metadata"
            artifact = _take(
                artifacts, "run walkthrough", run_id=run_id, work_item_id=work_id,
                company_id=COMPANY, goal_id=GOAL, artifact_type="run_walkthrough",
                created_by_agent_id=AGENT,
            )
            evidence = artifact.metadata_json.get("evidence") or {}
            assert artifact.content_hash == hash_evidence(evidence), "Incorrect artifact hash"
            evidence_links = {
                "status": "succeeded", "trigger": "work_item_run", "actor_id": OPERATOR,
                "company_id": COMPANY, "agent_id": AGENT, "goal_id": GOAL, "run_id": run_id,
                "work_item_id": work_id, "approvals": [approval.approval_id],
                "budget_usage": [charge.usage_id],
                "input_payload_hash": hash_evidence(run.input_event or {}),
                "output_payload_hash": hash_evidence({"output_events": run.output_events}),
            }
            assert all(evidence.get(key) == value for key, value in evidence_links.items()), (
                "Incorrect run evidence links"
            )
            acceptance = _take(
                acceptances, "accepted outcome", run_id=run_id, work_item_id=work_id,
                company_id=COMPANY, artifact_id=artifact.artifact_id,
                artifact_hash=artifact.content_hash, verdict="accepted", actor_id=OPERATOR,
            )
            acceptance_id = acceptance.acceptance_id
            assert [work.metadata_json.get(key) for key in OUTCOME_FIELDS] == [
                acceptance_id, acceptance_id, artifact.artifact_id,
            ], "Incorrect work outcome links"
            audit("execution.claimed", "execution", resource, actor_id=OPERATOR,
                  detail={"execution_id": execution_id, "intent_hash": digest})
            run_audits = [
                audit(action, "agent_run", run_id, actor_id=OPERATOR,
                      run_id=run_id, work_item_id=work_id).audit_event_id
                for action in ("agent_run.started", "agent_run.succeeded")
            ]
            assert sorted(evidence.get("audit_events") or []) == sorted(run_audits), (
                "Incorrect evidence audit links"
            )
            audit("artifact.created", "artifact", artifact.artifact_id, actor_id=OPERATOR,
                  run_id=run_id, work_item_id=work_id, detail={"content_hash": artifact.content_hash})
            audit("outcome.accepted", "artifact", artifact.artifact_id, actor_id=OPERATOR,
                  run_id=run_id, work_item_id=work_id,
                  detail={"acceptance_id": acceptance_id, "artifact_hash": artifact.content_hash})
            for intermediate in ("running", "blocked"):
                audit("work_item.updated", "work_item", work_id, actor_id=OPERATOR,
                      work_item_id=work_id, detail={"status": intermediate})
            audit("work_item.updated", "work_item", work_id, actor_id=OPERATOR,
                  work_item_id=work_id,
                  detail={"status": "completed", "command": "close", "acceptance_id": acceptance_id,
                          "owner_agent_id": AGENT, "owner_user_id": None})

    for label, rows in (
        ("work items", works), ("approvals", approvals), ("runs", runs), ("leases", leases),
        ("reservations", reservations), ("usage rows", usage), ("artifacts", artifacts),
        ("acceptances", acceptances), ("budget policies", policies), ("audit events", audits),
    ):
        assert not rows, f"Unexpected {label}"


async def _seed_lists(session: AsyncSession) -> None:
    stores = ControlPlaneStores(session)
    start = datetime(2024, 1, 1, 12, 30, 15, tzinfo=UTC)
    for index in range(100):
        at = start + timedelta(days=index)
        if index < 99:
            await stores.goals.create_goal(Goal(
                company_id=COMPANY, goal_id=f"g_fixture_{index:03d}",
                title=f"Fixture goal {index:03d}", status=GoalStatus.ACTIVE,
                created_at=at, updated_at=at,
            ))
        await stores.work_items.create_work_item(WorkItem(
            company_id=COMPANY, work_item_id=f"work_fixture_{index:03d}",
            title=f"Fixture work {index:03d}", goal_id=GOAL,
            created_at=at, updated_at=at,
        ))


def _samples(report: dict, rounds: int) -> list[dict]:
    def duration(ms: float) -> None:
        if type(ms) not in (int, float) or not math.isfinite(ms) or ms <= 0:
            raise ValueError("Expected a positive duration")

    stats = report["stats"]
    if stats["expected"] != 1 or any(stats[key] for key in ("skipped", "flaky", "unexpected")):
        raise ValueError("Expected one passing operator mix test")
    (suite,) = report["suites"]
    (spec,) = suite["specs"]
    (test,) = spec["tests"]
    (result,) = test["results"]
    if (
        report["errors"] or result["errors"] or result["retry"] != 0
        or test["expectedStatus"] != "passed" or test["status"] != "expected"
        or result["status"] != "passed"
    ):
        raise ValueError("Expected a successful first attempt")
    output = "".join(entry.get("text", "") for entry in result["stdout"])
    rows = [json.loads(line) for line in output.splitlines() if line.startswith('{"kind":"operator_mix_')]
    expected = [("operator_mix_case", i, s) for i in range(1, rounds) for s in SCENARIO_STATUS]
    if [(r["kind"], r["round"], r["scenario"]) for r in rows[:-1]] != expected:
        raise ValueError("Incomplete or out-of-order operator mix")
    for row in rows[:-1]:
        accepted = SCENARIO_STATUS[row["scenario"]] == "completed"
        if row["accepted"] is not accepted or row["cost_usd"] != (0.02 if accepted else 0):
            raise ValueError("Unexpected operator outcome or cost")
        if row["input_tokens"] or row["output_tokens"] or accepted != ("acceptance_receipt_ms" in row):
            raise ValueError("Unexpected operator usage or receipt")
        duration(row["workflow_ms"])
        if accepted:
            duration(row["acceptance_receipt_ms"])
    summary = rows[-1]
    duration(summary["measured_mix_ms"])
    if (summary["kind"], summary["warmup_rounds"], summary["measured_rounds"], summary["measured_samples"]) != (
        "operator_mix_summary", 1, rounds - 1, len(expected)
    ):
        raise ValueError("Unexpected operator mix summary")
    return rows


@asynccontextmanager
async def _child(
    *args: str, env: dict[str, str], stdout: Any = asyncio.subprocess.DEVNULL,
) -> AsyncIterator[asyncio.subprocess.Process]:
    child = await create_subprocess_exec(
        *args, cwd=FRONTEND, env=env, stdout=stdout, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        yield child
    finally:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
        with suppress(TimeoutError):
            await asyncio.wait_for(child.wait(), 10)
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        await child.wait()


async def _browser(api_port: int, rounds: int, wide: bool) -> list[dict]:
    with _loopback_listener() as address:
        port = address.getsockname()[1]
    origin = f"http://localhost:{port}"
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "PLAYWRIGHT_BROWSERS_PATH") if k in os.environ}
    with TemporaryDirectory() as work:
        web = dict(
            env, HOSTNAME="127.0.0.1", PORT=str(port), NODE_ENV="production",
            WEBUI_ADMIN_STORE_PATH=f"{work}/admin.json", AUTH_SECRET=secrets.token_urlsafe(),
            AUTH_URL=origin, NEXTAUTH_URL=origin, NEXT_TELEMETRY_DISABLED="1",
            CONTROL_PLANE_API_BASE_URL=f"http://127.0.0.1:{api_port}/api/v1",
            PM_API_KEY=AUTH["X-API-Key"], CONTROL_PLANE_INTERNAL_KEY=AUTH["X-Internal-Key"],
            CONTROL_PLANE_OPERATOR_TOKEN=AUTH["X-Control-Plane-Operator-Token"],
        )
        async with _child("node", ".next/standalone/server.js", env=web) as server:
            async with httpx.AsyncClient(trust_env=False) as client, asyncio.timeout(90):
                while True:
                    if server.returncode is not None:
                        raise RuntimeError("The production console did not start")
                    try:
                        response = await client.get(f"{origin}/api/auth/bootstrap-admin")
                        response.raise_for_status()
                        break
                    except httpx.ConnectError:
                        await asyncio.sleep(0.1)
            runner = dict(
                env, PLAYWRIGHT_BASE_URL=origin, PLAYWRIGHT_SKIP_WEB_SERVER="1",
                REAL_OPERATOR_MIX_E2E="1", REAL_OPERATOR_MIX_SMOKE=str(int(rounds == 2)),
                REAL_OPERATOR_MIX_WIDE=str(int(wide)),
            )
            with TemporaryFile() as output:
                async with _child(
                    "node", "node_modules/@playwright/test/cli.js", "test",
                    "e2e/control-plane-operator-mix.spec.ts", "--project=chromium", "--workers=1",
                    "--retries=0", "--reporter=json", f"--output={work}/results", env=runner, stdout=output,
                ) as browser:
                    if await asyncio.wait_for(browser.wait(), 480):
                        raise RuntimeError("Operator mix failed. Check the browser setup and fixture.")
                output.seek(0)
                return _samples(json.load(output), rounds)


@asynccontextmanager
async def _api(app: FastAPI) -> AsyncIterator[int]:
    api = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False, log_level="error"))
    # Uvicorn logs shutdown failures. The runner must propagate them before printing samples.
    async with app.router.lifespan_context(app):
        with _loopback_listener() as listener, patch.object(api, "capture_signals", nullcontext):
            task = asyncio.create_task(api.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(90):
                    while not api.started:
                        if task.done():
                            await task
                            raise RuntimeError("The synthetic API did not start")
                        await asyncio.sleep(0.01)
                yield listener.getsockname()[1]
            finally:
                api.should_exit = True
                await task


async def main(*, wide: bool, smoke: bool) -> None:
    if not __debug__:
        raise RuntimeError("Run with Python assertions enabled")
    with patch.dict(os.environ, {"PM_API_KEY": AUTH["X-API-Key"]}):
        from scripts import roadmap_acceptance_server as fixture

    rounds = 2 if smoke else 7
    async with _api(fixture.app) as port:
        if wide:
            async with fixture.sessions.begin() as session:
                await _seed_lists(session)
        launches = starts = 0

        async def launch(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            nonlocal launches, starts
            launches += 1
            child = await create_subprocess_exec(*args, **kwargs)
            starts += 1
            return child

        with patch("asyncio.create_subprocess_exec", launch):
            rows = await _browser(port, rounds, wide)
        assert launches == starts == 2 * rounds, "Unexpected executor process count"
        async with fixture.sessions() as session:
            await verify(session, rounds=rounds, wide=wide)
    print("\n".join(json.dumps(row, separators=(",", ":"), allow_nan=False) for row in rows))


async def _cli() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", choices=("tiny", "wide"), default="tiny")
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    task = asyncio.current_task()
    assert task is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    await main(wide=args.size == "wide", smoke=args.smoke)


if __name__ == "__main__":
    asyncio.run(_cli())
