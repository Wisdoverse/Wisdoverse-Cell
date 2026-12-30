"""Run a resumable synthetic operating-report first-success walkthrough.

Example::

    python scripts/first_success.py --base-url http://localhost:8000 \
      --company-id cmp_wisdoverse_cell --run-key report-demo \
      --checkpoint .artifacts/first-success-report-demo.json \
      --review-reason "Reviewed the linked synthetic sample report."

The fixture executor is invoked by the already-gated Control Plane local
process adapter. This CLI never enables adapters, changes server policy, or
approves execution. To run the separate deployed-agent workflow, use
``--workflow agent-http``; it reports the known service endpoints as pending
because the repository does not define a complete linked handoff contract.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from http.client import HTTPResponse
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPErrorProcessor, Request, build_opener

CONTROL_PLANE_PREFIX = "/api/v1/control-plane"
FIXTURE_PATH = Path(__file__).with_name("fixtures") / "operating_report.json"
ACTOR_ID = "first-success-cli"
AGENT_ID = "first-success-operating-report"
ALLOWLIST_KEY = "process:first-success-operating-report"
EXECUTOR_ACTION = "generate_operating_report"
AGENT_WORKFLOW_ENDPOINTS = (
    {
        "role": "Requirement Manager",
        "method": "POST",
        "path": "/api/v1/ingest/upload",
        "source": "agents/requirement_manager/api/ingest.py",
    },
    {
        "role": "Requirement Manager",
        "method": "POST",
        "path": "/api/v1/requirements/{requirement_id}/analyze",
        "source": "agents/requirement_manager/api/requirements.py",
    },
    {
        "role": "PJM",
        "method": "GET/POST",
        "path": "/api/v1/pm/decompose/{wp_id}[/retry|/approve|/reject]",
        "source": "agents/pjm_agent/api/decomposition.py",
    },
    {
        "role": "Dev",
        "method": "GET/POST",
        "path": "/api/v1/dev/tasks[/...|/{task_id}/retry|/approve|/cancel]",
        "source": "agents/dev_agent/api/dev.py",
    },
    {
        "role": "QA",
        "method": "POST",
        "path": "/api/v1/qa/run",
        "source": "agents/qa_agent/api/qa.py",
    },
)


class FirstSuccessError(RuntimeError):
    """Expected, safe-to-display first-success failure."""


class ResourceNotFound(FirstSuccessError):
    """The requested Control Plane resource does not exist."""


class JsonApi(Protocol):
    def get(self, path: str, *, params: dict[str, str] | None = None) -> dict[str, Any]: ...

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class RunOptions:
    base_url: str
    company_id: str
    run_key: str
    checkpoint: Path
    review_reason: str | None = None
    workflow: str = "synthetic-report"
    runtime_urls: dict[str, str | None] | None = None
    confirm_acceptance_id: str | None = None


class _RejectRedirects(HTTPErrorProcessor):
    def http_response(self, request: Request, response: HTTPResponse) -> HTTPResponse:
        # Reject the response before urllib reads the redirect location.
        if 300 <= response.status < 400:
            raise HTTPError(
                request.full_url, response.status, response.reason, response.headers, response
            )
        return cast(HTTPResponse, super().http_response(request, response))

    https_response = http_response


class ControlPlaneApi:
    """Small JSON HTTP client; response/error bodies are never printed."""

    def __init__(self, base_url: str, headers: dict[str, str] | None = None) -> None:
        self.base_url = _validate_base_url(base_url).rstrip("/")
        self._headers = {"Accept": "application/json"}
        self._headers.update(headers or {})
        self._opener = build_opener(_RejectRedirects())

    def get(self, path: str, *, params: dict[str, str] | None = None) -> dict[str, Any]:
        query = f"?{urlencode(params)}" if params else ""
        return self._request("GET", path + query)

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", path, body)

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        url = f"{self.base_url}{CONTROL_PLANE_PREFIX}{path}"
        data = (
            json.dumps(body, separators=(",", ":"), allow_nan=False).encode("utf-8")
            if body
            else None
        )
        headers = dict(self._headers)
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=30) as response:
                payload = response.read()
        except HTTPError as exc:
            if exc.code == 404:
                raise ResourceNotFound("Control Plane resource was not found.") from None
            raise FirstSuccessError(
                f"Control Plane request failed (HTTP {exc.code}); response details were redacted."
            ) from None
        except (URLError, TimeoutError, OSError):
            raise FirstSuccessError(
                "Control Plane request failed; connection details were redacted."
            ) from None
        try:
            result = json.loads(payload.decode("utf-8"))
        except (ValueError, RecursionError):
            raise FirstSuccessError("Control Plane returned an invalid JSON response.") from None
        if not isinstance(result, dict):
            raise FirstSuccessError("Control Plane returned an unexpected response shape.")
        return result


def headers_from_environment(environment: dict[str, str] | None = None) -> dict[str, str]:
    """Build auth headers exclusively from environment variables."""

    environment_values: Mapping[str, str] = os.environ if environment is None else environment
    headers: dict[str, str] = {}
    for variable, header in (
        ("INTERNAL_SERVICE_KEY", "X-Internal-Key"),
        ("CONTROL_PLANE_OPERATOR_TOKEN", "X-Control-Plane-Operator-Token"),
        ("PM_API_KEY", "X-API-Key"),
    ):
        value = environment_values.get(variable, "").strip()
        if value:
            headers[header] = value
    return headers


def run_first_success(options: RunOptions, api: JsonApi | None = None) -> dict[str, Any]:
    """Run the synthetic fixture path or return honest agent-flow status."""

    confirmation = options.confirm_acceptance_id
    if confirmation is not None and (
        options.workflow != "synthetic-report"
        or not confirmation.strip()
        or not (options.review_reason or "").strip()
    ):
        raise FirstSuccessError(
            "--confirm-acceptance-id requires a nonblank ID and --review-reason for synthetic-report."
        )
    if options.workflow == "agent-http":
        return agent_workflow_pending(
            options.base_url,
            runtime_urls=options.runtime_urls,
            headers=headers_from_environment(),
        )
    if options.workflow != "synthetic-report":
        raise FirstSuccessError("Unsupported first-success workflow.")
    if options.review_reason is not None and not options.review_reason.strip():
        raise FirstSuccessError("Review reason must contain non-whitespace text.")
    _validate_run_key(options.run_key)
    _validate_company_id(options.company_id)
    origin_fingerprint = _origin_fingerprint(options.base_url)
    checkpoint = _load_checkpoint(
        options.checkpoint,
        company_id=options.company_id,
        run_key=options.run_key,
        origin_fingerprint=origin_fingerprint,
    )
    review_unconfirmed = checkpoint.get("status") == "review_unconfirmed"
    if review_unconfirmed:
        if confirmation is None:
            raise FirstSuccessError(
                "The review is unconfirmed. Verify the current acceptance and supply "
                "--confirm-acceptance-id and --review-reason."
            )
        anchor_ids = (
            "budget_id",
            "goal_id",
            "agent_id",
            "work_item_id",
            "run_id",
            "artifact_id",
            "budget_usage_id",
        )
        if checkpoint.get("company_step_complete") is not True or not all(
            isinstance(checkpoint.get(field), str) and checkpoint[field].strip() for field in anchor_ids
        ):
            raise FirstSuccessError("The unconfirmed review checkpoint is missing required IDs.")
    elif confirmation is not None:
        raise FirstSuccessError("--confirm-acceptance-id requires an unconfirmed review checkpoint.")
    checkpoint["_checkpoint_path"] = None if review_unconfirmed else str(options.checkpoint)
    api = api or ControlPlaneApi(options.base_url, headers_from_environment())
    fixture = _load_fixture()
    started = time.perf_counter()

    company = _ensure_company(api, checkpoint, options.company_id)
    budget = _ensure_budget_policy(api, checkpoint, company)
    goal = _ensure_goal(api, checkpoint, company, options.run_key)
    agent = _ensure_agent(api, checkpoint, company, options.run_key, budget["budget_id"])
    work_item = _ensure_work_item(api, checkpoint, company, goal, agent, options.run_key)
    if not review_unconfirmed and not checkpoint["timings"].get("setup_time_seconds"):
        checkpoint["timings"]["setup_time_seconds"] = round(time.perf_counter() - started, 6)
    _save_checkpoint_from_run(checkpoint)

    run_started = time.perf_counter()
    run_id, artifact_id, safe_output = _ensure_run_and_evidence(
        api, checkpoint, company, agent, work_item, options.run_key, fixture
    )
    budget_usage = _ensure_budget_usage(
        api, checkpoint, company["company_id"], budget["budget_id"], run_id
    )
    if not review_unconfirmed and not checkpoint["timings"].get("output_time_seconds"):
        checkpoint["timings"]["output_time_seconds"] = round(time.perf_counter() - run_started, 6)

    work_item = api.get(
        f"/work-items/{checkpoint['work_item_id']}", params={"company_id": company["company_id"]}
    )
    status = work_item.get("status")
    if status in ("failed", "cancelled"):
        raise FirstSuccessError(f"The work item closed as {status}.")
    closed = status == "completed"
    acceptance_id: str | None
    if closed:
        acceptance_id = _validate_completed_work(work_item, checkpoint, artifact_id)
    else:
        acceptance_id = _validate_recorded_acceptance(work_item, checkpoint, artifact_id)

    if confirmation is not None:
        if acceptance_id != confirmation:
            raise FirstSuccessError("The confirmation does not match the current acceptance ID.")
        checkpoint["_checkpoint_path"] = str(options.checkpoint)

    if options.review_reason and not closed:
        acceptance_id = _review_and_close(
            api,
            checkpoint,
            artifact_id,
            acceptance_id,
            options.review_reason.strip(),
            options.run_key,
        )
        closed = True

    _record_review_state(checkpoint, acceptance_id, closed=closed)
    _save_checkpoint(options.checkpoint, checkpoint)

    return {
        "status": checkpoint["status"],
        "workflow": "synthetic-report",
        "synthetic": True,
        "company_id": company["company_id"],
        "goal_id": goal["goal_id"],
        "agent_id": agent["agent_id"],
        "work_item_id": work_item["work_item_id"],
        "run_id": run_id,
        "artifact_id": artifact_id,
        "budget_id": budget["budget_id"],
        "budget_usage_id": budget_usage["usage_id"],
        "budget_cost_usd": budget_usage["cost_usd"],
        "acceptance_id": acceptance_id,
        "accepted": checkpoint["accepted"],
        "closed": closed,
        "timings": dict(checkpoint["timings"]),
        "operating_report": safe_output,
        "note": "All report metrics are synthetic sample values, not company results.",
    }


RUNTIME_NAMES = ("requirement_manager", "pjm", "dev", "qa")
FIXED_SOFTWARE_CASES = (
    {
        "case_id": "software-requirement-intake",
        "expectation": "requirement content is accepted and linked",
    },
    {
        "case_id": "software-planning-handoff",
        "expectation": "a requirement produces a linked work package",
    },
    {
        "case_id": "software-development-handoff",
        "expectation": "work package produces verifiable implementation evidence",
    },
    {
        "case_id": "software-qa-handoff",
        "expectation": "QA result references the same work and implementation",
    },
)


def _probe_runtime(name: str, base_url: str, headers: dict[str, str]) -> dict[str, Any]:
    """Probe liveness/readiness and authenticated health detail only (read-only)."""
    origin = _validate_base_url(base_url)
    opener = build_opener(_RejectRedirects())
    result: dict[str, Any] = {"runtime": name, "configured": True, "probes": {}}
    for label, path, auth in (
        ("liveness", "/health", False),
        ("readiness", "/health/ready", False),
        ("authenticated_readiness", "/health/ready/detail", True),
    ):
        request_headers = {"Accept": "application/json"}
        if auth:
            request_headers.update(
                {
                    name: value
                    for name, value in headers.items()
                    if name.lower() in {"x-internal-key", "x-api-key"} and value
                }
            )
        request = Request(f"{origin}{path}", headers=request_headers, method="GET")
        status: int | None = None
        body: dict[str, Any] = {}
        try:
            with opener.open(request, timeout=5) as response:
                status = response.status
                payload = response.read()
            decoded = json.loads(payload.decode("utf-8"))
            if isinstance(decoded, dict):
                body = decoded
        except HTTPError as exc:
            status = exc.code
        except (URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
        result["probes"][label] = {
            "http_status": status,
            "ok": status is not None and 200 <= status < 300,
            "reported_status": body.get("status") if label != "authenticated_readiness" else None,
        }
    return result


def agent_workflow_pending(
    base_url: str,
    *,
    runtime_urls: dict[str, str | None] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Report fixed-case readiness and safe runtime probes, never workflow success."""

    _validate_base_url(base_url)
    urls = runtime_urls or {}
    probes = []
    for name in RUNTIME_NAMES:
        url = urls.get(name)
        if not url:
            probes.append({"runtime": name, "configured": False, "probes": {}})
        else:
            try:
                probes.append(_probe_runtime(name, url, headers or {}))
            except FirstSuccessError:
                probes.append(
                    {"runtime": name, "configured": True, "probes": {}, "url_valid": False}
                )
    return {
        "status": "pending",
        "workflow": "agent-http",
        "reason": (
            "The repository documents separate agent endpoints but no stable HTTP "
            "handoff contract that carries one accepted Requirement through PJM, "
            "Dev, and QA into a linked Control Plane artifact."
        ),
        "known_endpoints": list(AGENT_WORKFLOW_ENDPOINTS),
        "fixed_cases": list(FIXED_SOFTWARE_CASES),
        "runtime_probes": probes,
        "probe_scope": "read-only /health, /health/ready, and authenticated /health/ready/detail GETs",
        "completion_claimed": False,
        "next_contract_needed": (
            "Define and verify one company/work-item/run handoff across these services "
            "before automating the agent workflow."
        ),
    }


def _fixture_report(fixture: dict[str, Any]) -> dict[str, Any]:
    metrics = fixture["metrics"]
    revenue = float(metrics["recognized_revenue_usd"])
    expense = float(metrics["operating_expense_usd"])
    return {
        "synthetic": True,
        "report_type": "operating_report",
        "period": fixture["period"],
        "metrics": {
            "recognized_revenue_usd": revenue,
            "operating_expense_usd": expense,
            "net_operating_income_usd": round(revenue - expense, 2),
            "open_work_items": int(metrics["open_work_items"]),
            "at_risk_work_items": int(metrics["at_risk_work_items"]),
        },
        "metric_classification": "synthetic_sample",
    }


def run_fixture_executor(stdin: Any, stdout: Any, stderr: Any) -> int:
    """Read one runner request and emit a deterministic sample report as JSON."""

    try:
        request = json.load(stdin)
        input_value = request.get("input") if isinstance(request, dict) else None
        fixture = input_value.get("fixture") if isinstance(input_value, dict) else None
        if not isinstance(fixture, dict) or fixture.get("synthetic") is not True:
            raise ValueError("fixture is not marked synthetic")
        report = _fixture_report(fixture)
        report["notes"] = list(fixture.get("notes", []))
        response = {
            "schema_version": "1.0",
            "status": "succeeded",
            "summary": "Synthetic operating report generated by the local fixture executor.",
            "cost_usd": 0,
            "output": report,
            "artifact_references": [],
        }
        stdout.write(json.dumps(response, sort_keys=True, separators=(",", ":")) + "\n")
        return 0
    except (KeyError, TypeError, ValueError, OverflowError):
        stderr.write("invalid synthetic fixture input\n")
        return 2


def _ensure_company(api: JsonApi, checkpoint: dict[str, Any], company_id: str) -> dict[str, Any]:
    if checkpoint.get("company_step_complete"):
        company = api.get(f"/companies/{company_id}")
        _require_id(company, "company_id", company_id)
        return company
    try:
        company = api.get(f"/companies/{company_id}")
    except ResourceNotFound:
        try:
            company = api.post(
                "/companies",
                {
                    "company_id": company_id,
                    "name": "Wisdoverse Cell Synthetic First Success",
                    "mission": "Verify a synthetic operating-report workflow.",
                    "created_by": ACTOR_ID,
                    "metadata": {"synthetic_first_success": True},
                },
            )
        except FirstSuccessError:
            # A concurrent/resumed invocation may have created it after GET.
            company = api.get(f"/companies/{company_id}")
    _require_id(company, "company_id", company_id)
    checkpoint["company_id"] = company_id
    checkpoint["company_step_complete"] = True
    return company


def _ensure_budget_policy(
    api: JsonApi, checkpoint: dict[str, Any], company: dict[str, Any]
) -> dict[str, Any]:
    company_id = company["company_id"]
    budget_id = checkpoint.get("budget_id")
    policy: dict[str, Any] | None = None
    if budget_id:
        policy = api.get(f"/budgets/policies/{budget_id}", params={"company_id": company_id})
        _require_id(policy, "budget_id", budget_id)
        _validate_company_budget(policy, company_id)
        return policy

    policy = _find_active_company_budget(api, company_id)
    if policy is None:
        try:
            policy = api.post(
                "/budgets/policies",
                {
                    "company_id": company_id,
                    "scope": "company",
                    "period": "total",
                    "limit_usd": 0.01,
                    "warning_threshold": 1.0,
                    "status": "active",
                    "created_by": ACTOR_ID,
                    "metadata": {
                        "purpose": "first_success_synthetic_executor",
                        "max_execution_cost_usd": 0,
                        "synthetic": True,
                    },
                },
            )
        except FirstSuccessError:
            # Another operator may have created the active policy between GET and POST.
            policy = _find_active_company_budget(api, company_id)
            if policy is None:
                raise
    _validate_company_budget(policy, company_id)
    budget_id = _require_text(policy.get("budget_id"), "budget_id")
    checkpoint["budget_id"] = budget_id
    _save_checkpoint_from_run(checkpoint)
    return policy


def _find_active_company_budget(api: JsonApi, company_id: str) -> dict[str, Any] | None:
    rows = cast(
        list[dict[str, Any]],
        api.get(
            "/budgets/policies",
            params={
                "company_id": company_id,
                "scope": "company",
                "status": "active",
                "limit": "100",
            },
        ).get("budget_policies", []),
    )
    policies = [
        row
        for row in rows
        if row.get("company_id") == company_id
        and row.get("scope") == "company"
        and row.get("status") == "active"
        and row.get("scope_id") is None
    ]
    return min(policies, key=lambda row: str(row.get("budget_id", ""))) if policies else None


def _validate_company_budget(policy: dict[str, Any], company_id: str) -> None:
    if (
        policy.get("company_id") != company_id
        or policy.get("scope") != "company"
        or policy.get("scope_id") is not None
        or policy.get("status") != "active"
    ):
        raise FirstSuccessError(
            "The linked budget policy is not an active company policy for this company."
        )


def _ensure_budget_usage(
    api: JsonApi,
    checkpoint: dict[str, Any],
    company_id: str,
    budget_id: str,
    run_id: str,
) -> dict[str, Any]:
    rows = api.get(
        "/budgets/usage",
        params={
            "company_id": company_id,
            "budget_id": budget_id,
            "run_id": run_id,
            "limit": "100",
        },
    ).get("usage", [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise FirstSuccessError("The budget usage response has an invalid shape.")
    linked: list[dict[str, Any]] = [
        row
        for row in rows
        if row.get("company_id") == company_id
        and row.get("budget_id") == budget_id
        and row.get("run_id") == run_id
    ]
    if not linked:
        raise FirstSuccessError("The run has no durable usage record linked to its budget.")
    if len(linked) != 1:
        raise FirstSuccessError("The run has multiple usage records linked to its budget.")
    usage = linked[0]
    metadata = usage.get("metadata", {})
    if (
        not _is_zero_cost(usage.get("cost_usd"))
        or not isinstance(metadata, dict)
        or metadata.get("charged_ceiling", False) is not False
    ):
        raise FirstSuccessError("The budget usage record does not confirm actual zero cost.")
    usage_id = _require_text(usage.get("usage_id"), "budget usage ID")
    prior_usage_id = checkpoint.get("budget_usage_id")
    if prior_usage_id is not None and prior_usage_id != usage_id:
        raise FirstSuccessError("The budget usage record changed since the checkpoint was saved.")
    checkpoint["budget_usage_id"] = usage_id
    _save_checkpoint_from_run(checkpoint)
    return usage


def _ensure_goal(
    api: JsonApi,
    checkpoint: dict[str, Any],
    company: dict[str, Any],
    run_key: str,
) -> dict[str, Any]:
    company_id = company["company_id"]
    goal: dict[str, Any] | None = None
    if checkpoint.get("goal_id"):
        goal = api.get(f"/goals/{checkpoint['goal_id']}", params={"company_id": company_id})
        _require_id(goal, "goal_id", checkpoint["goal_id"])
        return goal
    rows = api.get(
        "/goals",
        params={
            "company_id": company_id,
            "search": f"Synthetic operating report {run_key}",
            "limit": "100",
        },
    ).get("goals", [])
    for row in rows:
        if (row.get("metadata") or {}).get("first_success_run_key") == run_key:
            goal = row
            break
    if goal is None:
        goal = api.post(
            "/goals",
            {
                "company_id": company_id,
                "title": f"Synthetic operating report {run_key}",
                "description": "Sample-only first-success walkthrough; no live metrics.",
                "status": "active",
                "success_metric": "A reviewed synthetic operating report is accepted.",
                "tags": ["synthetic", "first-success"],
                "created_by": ACTOR_ID,
                "metadata": {
                    "first_success_run_key": run_key,
                    "synthetic": True,
                    "metric_classification": "synthetic_sample",
                },
            },
        )
    goal_id = _require_text(goal.get("goal_id"), "goal_id")
    checkpoint["goal_id"] = goal_id
    return goal


def _ensure_agent(
    api: JsonApi,
    checkpoint: dict[str, Any],
    company: dict[str, Any],
    run_key: str,
    budget_id: str,
) -> dict[str, Any]:
    company_id = company["company_id"]
    if checkpoint.get("agent_id"):
        agent = api.get(f"/agents/{AGENT_ID}", params={"company_id": company_id})
        _validate_fixture_agent(agent, budget_id)
        return agent
    try:
        agent = api.get(f"/agents/{AGENT_ID}", params={"company_id": company_id})
    except ResourceNotFound:
        agent = api.post(
            "/agents",
            {
                "company_id": company_id,
                "agent_id": AGENT_ID,
                "display_name": "Synthetic Operating Report Fixture Executor",
                "agent_kind": "system_worker",
                "interaction_mode": "internal",
                "role": "reporter",
                "title": "Synthetic operating report",
                "domain": "operations",
                "adapter_type": "process",
                "adapter_config": _fixture_adapter_config(),
                "budget_policy_id": budget_id,
                "capabilities": ["generate_synthetic_operating_report"],
                "responsibilities": ["Produce fixture-only sample metrics."],
                "permissions": [
                    "work.execute",
                    "adapter:process",
                    f"tool:{EXECUTOR_ACTION}",
                ],
                "status": "active",
                "created_by": ACTOR_ID,
                "metadata": {
                    "first_success_run_key": run_key,
                    "synthetic": True,
                    "cost_ceiling_usd": 0,
                },
            },
        )
    _validate_fixture_agent(agent, budget_id)
    checkpoint["agent_id"] = AGENT_ID
    return agent


def _ensure_work_item(
    api: JsonApi,
    checkpoint: dict[str, Any],
    company: dict[str, Any],
    goal: dict[str, Any],
    agent: dict[str, Any],
    run_key: str,
) -> dict[str, Any]:
    company_id = company["company_id"]
    work_item: dict[str, Any] | None = None
    if checkpoint.get("work_item_id"):
        work_item = api.get(
            f"/work-items/{checkpoint['work_item_id']}", params={"company_id": company_id}
        )
        _require_id(work_item, "work_item_id", checkpoint["work_item_id"])
        return work_item
    external_ref = f"first-success:{run_key}"
    rows = api.get(
        "/work-items",
        params={
            "company_id": company_id,
            "search": f"Synthetic operating report {run_key}",
            "limit": "100",
        },
    ).get("work_items", [])
    for row in rows:
        if row.get("external_ref") == external_ref:
            work_item = row
            break
    if work_item is None:
        work_item = api.post(
            "/work-items",
            {
                "company_id": company_id,
                "title": f"Synthetic operating report {run_key}",
                "description": "Execute the sample report fixture and return its linked run evidence.",
                "status": "queued",
                "priority": "medium",
                "goal_id": goal["goal_id"],
                "owner_agent_id": agent["agent_id"],
                "source": "first_success_synthetic_fixture",
                "external_ref": external_ref,
                "approval_required": False,
                "created_by": ACTOR_ID,
                "metadata": {
                    "first_success_run_key": run_key,
                    "synthetic": True,
                    "metric_classification": "synthetic_sample",
                },
            },
        )
    work_item_id = _require_text(work_item.get("work_item_id"), "work_item_id")
    checkpoint["work_item_id"] = work_item_id
    return work_item


def _ensure_run_and_evidence(
    api: JsonApi,
    checkpoint: dict[str, Any],
    company: dict[str, Any],
    agent: dict[str, Any],
    work_item: dict[str, Any],
    run_key: str,
    fixture: dict[str, Any],
) -> tuple[str, str, dict[str, Any]]:
    company_id = company["company_id"]
    work_item_id = work_item["work_item_id"]
    agent_id = agent["agent_id"]
    response: dict[str, Any] = {}
    run_id = checkpoint.get("run_id")
    run: dict[str, Any] | None
    if run_id:
        run = api.get(f"/runs/{run_id}", params={"company_id": company_id})
        _require_id(run, "run_id", run_id)
    else:
        run = _find_prior_run(api, company_id, work_item_id, run_key)

    if run is None:
        metadata = work_item.get("metadata", {})
        if (
            work_item.get("status") in ("completed", "failed", "cancelled")
            or not isinstance(metadata, dict)
            or "accepted_artifact_id" in metadata
            or "acceptance_id" in metadata
            or "last_outcome_review_id" in metadata
            or checkpoint.get("acceptance_id") is not None
        ):
            raise FirstSuccessError("The work item review state requires a matching prior run.")
        checkpoint["workflow_started_at_ns"] = time.time_ns()
        response = api.post(
            f"/work-items/{work_item_id}/run",
            {
                "company_id": company_id,
                "agent_id": agent_id,
                "actor_id": ACTOR_ID,
                "idempotency_key": f"first-success:{run_key}:run",
                "require_open_work_item": True,
                "input": {"first_success_run_key": run_key, "fixture": fixture},
            },
        )
        run = response.get("run")
        if not isinstance(run, dict):
            raise FirstSuccessError("Work execution returned no run record.")
        if run.get("status") != "succeeded":
            raise FirstSuccessError(
                "The fixture execution did not succeed; no acceptance was attempted."
            )
    elif run.get("status") != "succeeded":
        raise FirstSuccessError("A prior run is incomplete or failed. Inspect it before retry.")
    for field, expected in (
        ("company_id", company_id),
        ("work_item_id", work_item_id),
        ("agent_id", agent_id),
    ):
        if field in run:
            _require_id(run, field, expected)
    run_id = _require_text(run.get("run_id"), "run_id")
    events = run.get("output_events")
    event = events[-1] if isinstance(events, list) and events else None
    artifact_id = _resolve_evidence_artifact_id(
        event, checkpoint.get("artifact_id"), response.get("evidence_artifact_id")
    )
    checkpoint["run_id"] = run_id
    if artifact_id is not None:
        checkpoint["artifact_id"] = artifact_id
    _save_checkpoint_from_run(checkpoint)

    artifact: dict[str, Any] | None
    if artifact_id is not None:
        artifact = api.get(f"/artifacts/{artifact_id}", params={"company_id": company_id})
        _require_id(artifact, "artifact_id", artifact_id)
    else:
        artifact = _find_run_artifact(api, company_id, work_item_id, run_id)
    if artifact is None:
        raise FirstSuccessError("The successful run has no linked evidence artifact.")
    _validate_artifact(artifact, company_id, work_item_id, run_id)
    if artifact_id is None:
        artifact_id = _require_text(artifact.get("artifact_id"), "artifact_id")
        checkpoint["artifact_id"] = artifact_id
        _save_checkpoint_from_run(checkpoint)

    metadata = run.get("metadata", {})
    if (
        not _is_zero_cost(run.get("cost_usd", 0))
        or not isinstance(metadata, dict)
        or metadata.get("cost_is_estimate", False) is not False
    ):
        raise FirstSuccessError("The run record contradicts actual zero cost.")
    expected_report = _fixture_report(fixture)
    if "output" in response:
        _validated_operating_report(response["output"], expected_report)
    payload = event.get("payload") if isinstance(event, dict) else None
    output = payload.get("output") if isinstance(payload, dict) else None
    report = _validated_operating_report(output, expected_report)
    return run_id, artifact_id, report


def _resolve_evidence_artifact_id(event: Any, checkpoint_id: Any, response_id: Any) -> str | None:
    artifact_id = None
    if isinstance(event, dict):
        if "event_type" in event and event["event_type"] != "agent.wakeup-completed":
            raise FirstSuccessError("The final run event does not confirm wakeup completion.")
        metadata = event.get("metadata", {})
        if not isinstance(metadata, dict):
            raise FirstSuccessError("The completion event has invalid metadata.")
        if "evidence_artifact_id" in metadata:
            if "event_type" not in event:
                raise FirstSuccessError("The evidence ID requires a wakeup completion event.")
            artifact_id = _require_text(metadata["evidence_artifact_id"], "evidence_artifact_id")

    for candidate in (checkpoint_id, response_id):
        if candidate is None:
            continue
        candidate = _require_text(candidate, "artifact_id")
        if artifact_id is not None and candidate != artifact_id:
            raise FirstSuccessError("Run evidence IDs do not agree.")
        artifact_id = candidate
    return artifact_id


def _find_prior_run(
    api: JsonApi, company_id: str, work_item_id: str, run_key: str
) -> dict[str, Any] | None:
    response = api.get(
        "/runs",
        params={"company_id": company_id, "work_item_id": work_item_id, "limit": "100"},
    )
    rows = response.get("runs", [])
    matching: list[dict[str, Any]] = []
    for row in rows:
        payload = (row.get("input_event") or {}).get("payload") or {}
        input_value = payload.get("input") or {}
        if input_value.get("first_success_run_key") == run_key:
            matching.append(row)
    if not matching:
        return None
    matching.sort(key=lambda row: str(row.get("started_at", "")), reverse=True)
    return matching[0]


def _find_run_artifact(
    api: JsonApi, company_id: str, work_item_id: str, run_id: str
) -> dict[str, Any] | None:
    rows = api.get(
        "/artifacts",
        params={
            "company_id": company_id,
            "run_id": run_id,
            "work_item_id": work_item_id,
            "limit": "2",
        },
    ).get("artifacts", [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise FirstSuccessError("The artifact list has an invalid shape.")
    if len(rows) > 1:
        raise FirstSuccessError("The successful run has multiple artifacts and no evidence ID.")
    return rows[0] if rows else None


def _review_and_close(
    api: JsonApi,
    checkpoint: dict[str, Any],
    artifact_id: str,
    acceptance_id: str | None,
    reason: str,
    run_key: str,
) -> str:
    company_id = checkpoint["company_id"]
    work_item_id = checkpoint["work_item_id"]
    if acceptance_id is None:
        checkpoint.update(status="review_unconfirmed", accepted=False, closed=False)
        _save_checkpoint_from_run(checkpoint)
        response = api.post(
            f"/work-items/{work_item_id}/accept",
            {
                "company_id": company_id,
                "artifact_id": artifact_id,
                "actor_id": ACTOR_ID,
                "verdict": "accepted",
                "reason": reason,
            },
        )
        acceptance = response.get("acceptance")
        if not isinstance(acceptance, dict) or acceptance.get("verdict") != "accepted":
            raise FirstSuccessError("Artifact review was not accepted; the work item remains open.")
        _require_id(acceptance, "artifact_id", artifact_id)
        if "run_id" in acceptance:
            _require_id(acceptance, "run_id", checkpoint["run_id"])
        acceptance_id = _require_text(acceptance.get("acceptance_id"), "acceptance_id")
        timings = checkpoint["timings"]
        started_at_ns = checkpoint.get("workflow_started_at_ns")
        if "workflow_to_acceptance_seconds" not in timings and type(started_at_ns) is int:
            elapsed_ns = time.time_ns() - started_at_ns
            if elapsed_ns >= 0:
                timings["workflow_to_acceptance_seconds"] = round(elapsed_ns / 1_000_000_000, 6)

    _record_review_state(checkpoint, acceptance_id, closed=False)
    _save_checkpoint_from_run(checkpoint)
    closed = api.post(
        f"/work-items/{work_item_id}/close",
        {
            "company_id": company_id,
            "status": "completed",
            "expected_acceptance_id": acceptance_id,
            "actor_id": ACTOR_ID,
            "reason": f"Explicit review completed for synthetic first-success run {run_key}.",
        },
    )
    return _validate_completed_work(closed, checkpoint, artifact_id)


def _validate_completed_work(receipt: Any, checkpoint: dict[str, Any], artifact_id: str) -> str:
    if not isinstance(receipt, dict) or receipt.get("status") != "completed":
        raise FirstSuccessError("The close receipt does not confirm completion.")
    acceptance_id = _validate_recorded_acceptance(receipt, checkpoint, artifact_id)
    if acceptance_id is None:
        raise FirstSuccessError("The close receipt does not confirm acceptance.")
    return acceptance_id


def _validate_recorded_acceptance(
    work_item: dict[str, Any], checkpoint: dict[str, Any], artifact_id: str
) -> str | None:
    _require_id(work_item, "company_id", checkpoint["company_id"])
    _require_id(work_item, "work_item_id", checkpoint["work_item_id"])
    metadata = work_item.get("metadata", {})
    if not isinstance(metadata, dict):
        raise FirstSuccessError("The work item review metadata has an invalid shape.")
    prior_acceptance_id = checkpoint.get("acceptance_id")
    if "accepted_artifact_id" not in metadata and "acceptance_id" not in metadata:
        if prior_acceptance_id is not None:
            raise FirstSuccessError("The work item has no matching accepted artifact.")
        return None
    _require_id(metadata, "accepted_artifact_id", artifact_id)
    acceptance_id = _require_text(metadata.get("acceptance_id"), "acceptance_id")
    _require_id(
        metadata,
        "acceptance_id",
        acceptance_id if prior_acceptance_id is None else prior_acceptance_id,
    )
    return acceptance_id


def _record_review_state(
    checkpoint: dict[str, Any], acceptance_id: str | None, *, closed: bool
) -> None:
    if closed:
        checkpoint["status"] = "completed"
    elif acceptance_id is not None:
        checkpoint["status"] = "awaiting_closure"
    else:
        checkpoint["status"] = "awaiting_explicit_review"
    if acceptance_id is not None:
        checkpoint["acceptance_id"] = acceptance_id
    checkpoint["accepted"] = acceptance_id is not None
    checkpoint["closed"] = closed


def _fixture_adapter_config() -> dict[str, Any]:
    return {
        "action": EXECUTOR_ACTION,
        "allowlist_key": ALLOWLIST_KEY,
        "contract_version": "1.0",
        "command": [sys.executable, str(Path(__file__).resolve()), "--fixture-executor"],
        "max_cost_usd": 0,
        "timeout_sec": 30,
    }


def _validate_fixture_agent(agent: dict[str, Any], budget_id: str) -> None:
    config = agent.get("adapter_config")
    permissions = agent.get("permissions")
    required_permissions = ("work.execute", "adapter:process", f"tool:{EXECUTOR_ACTION}")
    if (
        agent.get("agent_id") != AGENT_ID
        or agent.get("adapter_type") != "process"
        or agent.get("status") != "active"
        or not isinstance(config, dict)
        or config.get("allowlist_key") != ALLOWLIST_KEY
        or config.get("action") != EXECUTOR_ACTION
        or config.get("contract_version") != "1.0"
        or agent.get("budget_policy_id") != budget_id
        or not _is_zero_cost(config.get("max_cost_usd"))
        or not isinstance(permissions, list)
        or not all(permission in permissions for permission in required_permissions)
    ):
        raise FirstSuccessError(
            "The existing fixture role does not match the required gated zero-cost contract."
        )


def _validated_operating_report(output: Any, expected: dict[str, Any]) -> dict[str, Any]:
    if (
        not isinstance(output, dict)
        or output.get("status") != "ok"
        or output.get("adapter") != "process"
    ):
        raise FirstSuccessError("The run has no successful local process output.")
    if (
        not _is_zero_cost(output.get("cost_usd"))
        or output.get("cost_is_estimate", False) is not False
    ):
        raise FirstSuccessError("The local fixture executor did not confirm actual zero cost.")
    report = output.get("response")
    report_error = "The operating report does not match the synthetic fixture."
    if (
        not isinstance(report, dict)
        or report.get("synthetic") is not True
        or report.get("report_type") != expected["report_type"]
        or report.get("metric_classification") != expected["metric_classification"]
        or report.get("period") != expected["period"]
    ):
        raise FirstSuccessError(report_error)
    metrics = report.get("metrics")
    if not isinstance(metrics, dict):
        raise FirstSuccessError(report_error)
    for key, expected_value in expected["metrics"].items():
        value = metrics.get(key)
        allowed_types = (int,) if type(expected_value) is int else (int, float)
        if type(value) not in allowed_types or value != expected_value:
            raise FirstSuccessError(report_error)
    return {
        "period": expected["period"],
        "metric_classification": expected["metric_classification"],
        "metrics": expected["metrics"],
    }


def _validate_artifact(
    artifact: dict[str, Any], company_id: str, work_item_id: str, run_id: str
) -> None:
    if (
        artifact.get("company_id") != company_id
        or artifact.get("work_item_id") != work_item_id
        or artifact.get("run_id") != run_id
        or not artifact.get("content_hash")
    ):
        raise FirstSuccessError("Run evidence is not linked to the expected company and work item.")


def _load_fixture() -> dict[str, Any]:
    try:
        value = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise FirstSuccessError("The checked-in operating-report fixture is unavailable.") from None
    if not isinstance(value, dict):
        raise FirstSuccessError("The operating-report fixture has an invalid shape.")
    if value.get("synthetic") is not True:
        raise FirstSuccessError("The operating-report fixture must be marked synthetic.")
    return value


def _load_checkpoint(
    path: Path, *, company_id: str, run_key: str, origin_fingerprint: str
) -> dict[str, Any]:
    if not path.exists():
        return {
            "schema_version": 1,
            "company_id": company_id,
            "run_key": run_key,
            "origin_fingerprint": origin_fingerprint,
            "status": "started",
            "timings": {"setup_time_seconds": 0.0, "output_time_seconds": 0.0},
        }
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise FirstSuccessError(
            "The checkpoint is unreadable; preserve it and inspect it manually."
        ) from None
    if not isinstance(value, dict):
        raise FirstSuccessError("The checkpoint has an invalid shape.")
    if (
        value.get("schema_version") != 1
        or value.get("company_id") != company_id
        or value.get("run_key") != run_key
        or value.get("origin_fingerprint") != origin_fingerprint
    ):
        raise FirstSuccessError(
            "Checkpoint company, run key, or API origin does not match this invocation."
        )
    value.setdefault("timings", {"setup_time_seconds": 0.0, "output_time_seconds": 0.0})
    return value


def _save_checkpoint(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    public_value = {key: item for key, item in value.items() if not key.startswith("_")}
    encoded = json.dumps(public_value, sort_keys=True, indent=2, allow_nan=False) + "\n"
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _save_checkpoint_from_run(checkpoint: dict[str, Any]) -> None:
    path_value = checkpoint.get("_checkpoint_path")
    if path_value:
        _save_checkpoint(Path(path_value), checkpoint)


def _validate_base_url(value: str) -> str:
    parsed = urlsplit(value.strip())
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise FirstSuccessError(
            "--base-url must be an HTTP(S) origin without credentials, path, query, or fragment."
        )
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise FirstSuccessError(
            "HTTP is allowed only for localhost; use HTTPS for remote services."
        )
    return value.strip().rstrip("/")


def _origin_fingerprint(base_url: str) -> str:
    parsed = urlsplit(_validate_base_url(base_url))
    origin = f"{parsed.scheme}://{parsed.netloc.lower()}"
    return hashlib.sha256(origin.encode()).hexdigest()


def _validate_run_key(value: str) -> None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,47}", value):
        raise FirstSuccessError(
            "--run-key must use 1-48 lowercase letters, numbers, dots, _ or -. "
        )


def _validate_company_id(value: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", value):
        raise FirstSuccessError("--company-id contains unsupported characters.")


def _require_id(payload: dict[str, Any], field: str, expected: str) -> None:
    if payload.get(field) != expected:
        raise FirstSuccessError(f"Control Plane returned an unexpected {field}.")


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FirstSuccessError(f"Control Plane returned no {field}.")
    return value.strip()


def _is_zero_cost(value: Any) -> bool:
    return type(value) in (int, float) and value == 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="Control Plane HTTP(S) origin")
    parser.add_argument(
        "--workflow",
        choices=("synthetic-report", "agent-http"),
        default="synthetic-report",
        help="Run the zero-cost local fixture or report the deployed-agent flow status.",
    )
    parser.add_argument(
        "--company-id", default=os.getenv("CONTROL_PLANE_COMPANY_ID", "cmp_first_success_demo")
    )
    parser.add_argument("--run-key", default="operating-report-demo")
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=Path(".artifacts/first-success-operating-report.json"),
        help="Private checkpoint containing IDs only; reused to avoid duplicate work.",
    )
    parser.add_argument(
        "--review-reason",
        help="Explicitly accept the linked artifact and close the work item after review.",
    )
    parser.add_argument(
        "--confirm-acceptance-id",
        help="Confirm the current acceptance ID after an interrupted review. Requires --review-reason.",
    )
    parser.add_argument("--fixture-executor", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--requirement-manager-url", default=os.getenv("FIRST_SUCCESS_REQUIREMENT_MANAGER_URL")
    )
    parser.add_argument("--pjm-url", default=os.getenv("FIRST_SUCCESS_PJM_URL"))
    parser.add_argument("--dev-url", default=os.getenv("FIRST_SUCCESS_DEV_URL"))
    parser.add_argument("--qa-url", default=os.getenv("FIRST_SUCCESS_QA_URL"))
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "--fixture-executor" in arguments:
        return run_fixture_executor(sys.stdin, sys.stdout, sys.stderr)
    args = _parser().parse_args(arguments)
    try:
        args.checkpoint.parent.mkdir(parents=True, exist_ok=True)
        lock_path = args.checkpoint.with_suffix(args.checkpoint.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a", encoding="utf-8") as lock_stream:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            options = RunOptions(
                base_url=args.base_url,
                company_id=args.company_id,
                run_key=args.run_key,
                checkpoint=args.checkpoint,
                review_reason=args.review_reason,
                confirm_acceptance_id=args.confirm_acceptance_id,
                workflow=args.workflow,
                runtime_urls={
                    "requirement_manager": args.requirement_manager_url,
                    "pjm": args.pjm_url,
                    "dev": args.dev_url,
                    "qa": args.qa_url,
                },
            )
            report = run_first_success(options)
    except BlockingIOError:
        print("Another first-success invocation holds this checkpoint lock.", file=sys.stderr)
        return 2
    except FirstSuccessError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
