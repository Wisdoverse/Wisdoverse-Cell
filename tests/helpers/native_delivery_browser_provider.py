"""Loopback OpenProject and Forge contracts for the native browser fixture."""

import json
import re
from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Request

CHILDREN = (8814, 8832)


class DeliveryFixtureLLM:
    """Deterministic output for the real extraction, decomposition and planning code."""

    async def complete(self, *, prompt: str, agent_id: str, task_type: str, **_):
        if (agent_id, task_type) == ("requirement-manager", "extraction"):
            return json.dumps({"requirements": [{"title": "Add a scoped export", "description": "Include approved rows."}]})
        if (agent_id, task_type) == ("pjm-agent", "decompose"):
            return json.dumps({"summary": "Export", "subtasks": [{
                "subject": "Export approved evidence", "estimated_days": 1,
                "children": [{"subject": "Implement export", "estimated_hours": 2},
                             {"subject": "Test export", "estimated_hours": 1}],
            }]})
        if (agent_id, task_type) != ("dev-agent", "workflow_planning"):
            raise ValueError("Unexpected fixture LLM action")
        match = re.search(r'"wp_id"\s*:\s*(\d+)', prompt)
        wp_id = int(match.group(1)) if match else None
        if wp_id not in CHILDREN:
            raise ValueError("The task is outside the fixture roster")
        return json.dumps({"name": f"Native child {wp_id}", "nodes": [{
            "name": "review and publish", "config": {"tags": ["review", "acceptance"],
            "prompt": f"Verify the export and git push to dev/wp-{wp_id}."},
        }]})


def create_delivery_provider(push_branch: Callable[[int], None]) -> FastAPI:
    app = FastAPI()
    written: dict[int, dict] = {}
    workflows: dict[str, dict] = {}

    def authorize(request: Request, expected: str) -> None:
        if request.headers.get("Authorization") != expected:
            raise HTTPException(401)

    @app.get("/api/v3/work_packages/902")
    async def get_parent(request: Request):
        authorize(request, "Basic YXBpa2V5OnN5bnRoZXRpYy1vcC1rZXk=")
        return {"id": 902, "_links": {"project": {"href": "/api/v3/projects/71"}}}

    @app.get("/api/v3/projects/71/types")
    async def get_project_types(request: Request):
        authorize(request, "Basic YXBpa2V5OnN5bnRoZXRpYy1vcC1rZXk=")
        return {"_embedded": {"elements": [{"id": 272}, {"id": 267}]}}

    @app.post("/api/v3/projects/71/work_packages")
    async def create_child(request: Request):
        authorize(request, "Basic YXBpa2V5OnN5bnRoZXRpYy1vcC1rZXk=")
        body = await request.json()
        index = len(written)
        if index > len(CHILDREN):
            raise HTTPException(409)
        parent = 7712 if index else 902
        wp_type = 267 if index else 272
        if body.get("_links") != {"parent": {"href": f"/api/v3/work_packages/{parent}"},
                                  "type": {"href": f"/api/v3/types/{wp_type}"}}:
            raise HTTPException(422)
        wp_id = (7712, *CHILDREN)[index]
        written[wp_id] = body
        return {
            "id": wp_id,
            "subject": body["subject"],
            "_links": {**body["_links"], "project": {"href": "/api/v3/projects/71"}},
        }

    @app.post("/api/v1/workflows")
    async def create_workflow(request: Request):
        authorize(request, "Bearer synthetic-forge-token")
        plan = await request.json()
        wp_id = next((child for child in CHILDREN if plan.get("name") == f"Native child {child}"), None)
        if wp_id not in written or any(wf["child_wp_id"] == wp_id for wf in workflows.values()):
            raise HTTPException(409)
        workflow_id = f"forge-fixture-{wp_id}"
        workflows[workflow_id] = {"id": workflow_id, "status": "draft", "child_wp_id": wp_id}
        return {"workflow": workflows[workflow_id]}

    @app.post("/api/v1/workflows/{workflow_id}/run")
    async def run_workflow(workflow_id: str, request: Request):
        authorize(request, "Bearer synthetic-forge-token")
        workflow = workflows.get(workflow_id)
        if workflow is None or workflow["status"] != "draft":
            raise HTTPException(409)
        push_branch(workflow["child_wp_id"])
        workflow["status"] = "completed"
        return {"workflow": workflow, "status": "started"}

    @app.get("/api/v1/workflows/{workflow_id}/status")
    async def get_workflow(workflow_id: str, request: Request):
        authorize(request, "Bearer synthetic-forge-token")
        workflow = workflows.get(workflow_id)
        if workflow is None:
            raise HTTPException(404)
        return {"workflow": workflow, "nodes": []}

    return app
