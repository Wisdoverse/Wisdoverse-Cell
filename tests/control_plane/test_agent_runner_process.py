"""Local executor communication tests with real subprocess pipes."""

import asyncio
import json
import sys

import pytest

from shared.control_plane.agent_runner import AgentWakeupError, ControlPlaneAgentRunner
from shared.control_plane.domain.agent_wakeup_adapter import AgentWakeupAdapterConfig
from shared.control_plane.models import AgentRole

OUTPUT = json.dumps({
    "schema_version": "1.0",
    "status": "succeeded",
    "summary": "Process completed without stdin.",
    "cost_usd": 0.02,
    "output": {},
    "artifact_references": [],
})


@pytest.mark.parametrize(
    ("exit_code", "output", "expected_error"),
    [(0, OUTPUT, None), (7, OUTPUT, "local_adapter_failed"), (0, "invalid", "executor_contract_invalid")],
)
@pytest.mark.asyncio
async def test_process_that_exits_before_stdin_feed_still_validates_result(
    monkeypatch, exit_code, output, expected_error,
):
    spawn = asyncio.create_subprocess_exec

    async def exited_before_feed(*args, **kwargs):
        child = await spawn(*args, **kwargs)
        await child.wait()
        assert child.stdin is not None and child.stdin.is_closing()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", exited_before_feed)
    adapter = AgentWakeupAdapterConfig.from_agent_role(
        AgentRole(
            company_id="cmp_process_test",
            agent_id="agent-process-test",
            display_name="Process test executor",
            adapter_type="process",
            adapter_config={
                "command": [sys.executable, "-c", f"print({output!r}); raise SystemExit({exit_code})"],
                "contract_version": "1.0",
            },
        )
    )
    runner = ControlPlaneAgentRunner(repo=object())

    if expected_error is not None:
        with pytest.raises(AgentWakeupError) as error:
            await runner._execute_process(adapter, {"input": "The child can ignore stdin."})
        assert error.value.detail == expected_error
    else:
        result = await runner._execute_process(adapter, {"input": "The child can ignore stdin."})
        assert result["status"] == "ok"
        assert result["cost_usd"] == 0.02
