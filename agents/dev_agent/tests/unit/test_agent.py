from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agents.dev_agent.core.workflow_validator import ValidationResult
from agents.dev_agent.models.schemas import (
    RiskLevel,
    SanitizedTask,
    WorkflowNode,
    WorkflowPlan,
)
from agents.dev_agent.service import agent as agent_module
from agents.dev_agent.service.agent import DevAgent
from shared.schemas.event import Event, EventTypes


class _HealthyDbManager:
    @asynccontextmanager
    async def session(self):
        yield AsyncMock()


def test_agent_id():
    agent = DevAgent()
    assert agent.agent_id == "dev-agent"


def test_subscribed_events():
    agent = DevAgent()
    assert EventTypes.PM_TASKS_READY_FOR_DEV in agent.subscribed_events
    assert EventTypes.QA_ACCEPTANCE_COMPLETED in agent.subscribed_events


def test_published_events():
    agent = DevAgent()
    assert EventTypes.DEV_WORKFLOW_CREATED in agent.published_events
    assert EventTypes.DEV_MR_CREATED in agent.published_events
    assert EventTypes.DEV_TASK_COMPLETED in agent.published_events
    assert EventTypes.DEV_TASK_FAILED in agent.published_events
    assert EventTypes.QA_RUN_REQUESTED in agent.published_events


@pytest.mark.asyncio
async def test_handle_event_unknown_type():
    agent = DevAgent()
    event = Event.create(event_type="unknown.event", source_agent="test", payload={})
    result = await agent.handle_event(event)
    assert result == []


@pytest.mark.asyncio
async def test_handle_request_unknown_action():
    agent = DevAgent()
    result = await agent.handle_request({"action": "nonexistent"})
    assert "error" in result
    assert result["error_code"] == "database_not_initialized"


@pytest.mark.asyncio
async def test_health_check_reports_wired_dependencies():
    agent = DevAgent()
    agent._db_manager = _HealthyDbManager()
    agent._notifier = object()
    agent._forge = object()
    agent._gitlab_client = object()

    with patch.object(agent_module.settings, "agentforge_api_url", "http://forge"):
        with patch.object(agent_module.settings, "dev_gitlab_api_url", "http://gitlab"):
            with patch.object(agent_module.settings, "dev_gitlab_project_id", 1):
                result = await agent.health_check()

    assert result == {
        "database": True,
        "notifier": True,
        "agentforge_client": True,
        "gitlab_client": True,
    }


@pytest.mark.asyncio
async def test_health_check_uses_injected_health_store():
    health_store = AsyncMock()
    health_store.is_database_ready = AsyncMock(return_value=True)
    agent = DevAgent(health_store=health_store)
    agent._notifier = object()

    with patch.object(agent_module.settings, "agentforge_api_url", None):
        with patch.object(agent_module.settings, "dev_gitlab_api_url", None):
            with patch.object(agent_module.settings, "dev_gitlab_project_id", None):
                result = await agent.health_check()

    assert result == {"database": True, "notifier": True}
    health_store.is_database_ready.assert_awaited_once()


@pytest.mark.asyncio
async def test_critical_task_rejected():
    agent = DevAgent()
    event = Event.create(
        event_type=EventTypes.PM_TASKS_READY_FOR_DEV,
        source_agent="pjm-agent",
        payload={
            "wp_id": 100,
            "tasks": [
                {
                    "id": 1,
                    "title": "Database migration",
                    "description": "Run alembic migration",
                    "estimated_hours": 2,
                }
            ],
        },
        trace_id="trace-dev",
    )
    result = await agent.handle_event(event)
    assert len(result) == 1
    assert result[0].event_type == EventTypes.DEV_TASK_FAILED
    assert result[0].metadata.trace_id == "trace-dev"


@pytest.mark.asyncio
async def test_execute_workflow_preserves_trace_id():
    agent = DevAgent()
    agent._forge = AsyncMock()
    agent._forge.create_workflow = AsyncMock(return_value="wf-agentforge")
    agent._forge.run_workflow = AsyncMock()
    repo = AsyncMock()
    task_record = MagicMock(id="dev-123", wp_id=123, native_child=None)
    plan = WorkflowPlan(
        name="dev-task-wp-123",
        description="Implement traced workflow",
        nodes=[WorkflowNode(name="plan", config={})],
    )

    result = await agent._execute_workflow(
        plan,
        task_record,
        repo,
        trace_id="trace-dev",
    )

    assert len(result) == 1
    assert result[0].event_type == EventTypes.DEV_WORKFLOW_CREATED
    assert result[0].metadata.trace_id == "trace-dev"


@pytest.mark.asyncio
async def test_plan_and_execute_injects_project_id_before_submit():
    agent = DevAgent()
    sanitized = SanitizedTask(
        title="Add projectId",
        description="Inject AgentForge projectId into node config",
        estimated_hours=2,
        wp_id=321,
        related_files=["agents/dev_agent/service/agent.py"],
        risk_level=RiskLevel.MEDIUM,
    )
    task_record = MagicMock(id="dev-321", wp_id=321, native_child=None)
    repo = AsyncMock()
    repo.update_status = AsyncMock(return_value=True)
    log_repo = AsyncMock()

    plan = WorkflowPlan(
        name="dev-task-wp-321",
        description="Inject runtime config",
        nodes=[
            WorkflowNode(
                name="plan",
                config={
                    "prompt": "Edit agents/dev_agent/service/agent.py",
                    "tags": ["plan"],
                },
            ),
            WorkflowNode(
                name="acceptance",
                dependsOn=["plan"],
                config={
                    "prompt": "Verify agents/dev_agent/service/agent.py",
                    "tags": ["acceptance"],
                },
            ),
        ],
    )

    agent._planner.plan = AsyncMock(return_value=plan)
    agent._validator.validate = MagicMock(return_value=ValidationResult())
    agent._router.route = MagicMock(return_value="codex")
    agent._execute_workflow = AsyncMock(return_value=[])

    with patch.object(
        agent_module.settings,
        "dev_agentforge_project_id",
        "wisdoverse-cell",
        create=True,
    ):
        await agent.plan_and_execute_existing_task(
            sanitized=sanitized,
            task_record=task_record,
            repo=repo,
            log_repo=log_repo,
            risk=RiskLevel.MEDIUM,
        )

    submitted_plan = agent._execute_workflow.await_args.args[0]
    assert all(
        node.config["projectId"] == "wisdoverse-cell" for node in submitted_plan.nodes
    )
    assert all(node.config["cliTool"] == "codex" for node in submitted_plan.nodes)

    stored_workflow = log_repo.create_log.await_args.kwargs["workflow_json"]
    assert all(
        node["config"]["projectId"] == "wisdoverse-cell"
        for node in stored_workflow["nodes"]
    )


@pytest.mark.asyncio
async def test_high_risk_plan_records_control_plane_approval_id():
    agent = DevAgent()
    sanitized = SanitizedTask(
        title="High risk workflow",
        description="Touches infrastructure",
        estimated_hours=2,
        wp_id=322,
        related_files=["deploy/prod"],
        risk_level=RiskLevel.HIGH,
    )
    task_record = MagicMock(id="dev-322", wp_id=322, native_child=None)
    repo = AsyncMock()
    repo.update_status = AsyncMock(return_value=True)
    log_repo = AsyncMock()

    plan = WorkflowPlan(
        name="dev-task-wp-322",
        description="Infra edit",
        nodes=[WorkflowNode(name="plan", config={"tags": ["infra"]})],
    )

    agent._planner.plan = AsyncMock(return_value=plan)
    agent._validator.validate = MagicMock(return_value=ValidationResult())
    agent._router.route = MagicMock(return_value="codex")
    agent._approval_gate = MagicMock()
    agent._approval_gate.request_approval = AsyncMock(
        return_value=SimpleNamespace(approval_id="appr_dev_high")
    )
    agent._approval_gate.enforced = False

    await agent.plan_and_execute_existing_task(
        sanitized=sanitized,
        task_record=task_record,
        repo=repo,
        log_repo=log_repo,
        risk=RiskLevel.HIGH,
    )

    stored_workflow = log_repo.create_log.await_args.kwargs["workflow_json"]
    assert stored_workflow["control_plane_approval_id"] == "appr_dev_high"
    repo.update_status.assert_any_await(task_record.id, "awaiting_approval")
    agent._approval_gate.request_approval.assert_awaited_once()
