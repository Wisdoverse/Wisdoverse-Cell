"""Local executor communication tests with real subprocess pipes."""

import asyncio
import json
import sys
from unittest.mock import Mock

import pytest

from shared.control_plane.agent_runner import AgentWakeupError, ControlPlaneAgentRunner
from shared.control_plane.domain.agent_wakeup_adapter import AgentWakeupAdapterConfig
from shared.control_plane.models import AgentRole
from shared.protocols.executor import ExecutorRequest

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
    write = Mock()

    async def exited_before_feed(*args, **kwargs):
        child = await spawn(*args, **kwargs)
        await child.wait()
        assert child.stdin is not None and child.stdin.is_closing()
        write.side_effect = child.stdin.write
        monkeypatch.setattr(child.stdin, "write", write)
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
    write.assert_not_called()


DUPLEX_RESPONSE = json.dumps({
    "schema_version": "1.0",
    "status": "succeeded",
    "summary": "The executor read the complete request.",
    "cost_usd": 0.02,
}).encode()
OUTPUT_LIMIT = 1_000_000


@pytest.mark.parametrize(
    ("input_size", "stdout_padding", "stderr_size", "overflows"),
    [
        pytest.param(32, 32, 32, False, id="small"),
        pytest.param(32, 320_000, 320_000, False, id="large-output"),
        pytest.param(350_000, 32, 32, False, id="large-input"),
        pytest.param(
            350_000, OUTPUT_LIMIT - len(DUPLEX_RESPONSE), OUTPUT_LIMIT, False,
            id="large-input-and-both-streams-at-limit",
        ),
        pytest.param(350_000, OUTPUT_LIMIT + 1, 32, True, id="stdout-overflow"),
        pytest.param(350_000, 32, OUTPUT_LIMIT + 1, True, id="stderr-overflow"),
    ],
)
@pytest.mark.asyncio
async def test_process_drains_bounded_output_while_feeding_stdin(
    input_size, stdout_padding, stderr_size, overflows,
):
    request = ExecutorRequest(
        schema_version="1.0",
        company_id="cmp_process_test",
        action="wakeup",
        agent_id="agent-process-test",
        run_id="run-process-duplex",
        input={"body": "p" * input_size + " café"},
        max_cost_usd=1.0,
    )
    source = f"""
import json
import signal
import sys

signal.alarm(5)
sys.stderr.buffer.write(b"Starting executor\\n".ljust({stderr_size}, b"."))
sys.stderr.buffer.flush()
sys.stdout.buffer.write(b" " * {stdout_padding})
sys.stdout.buffer.flush()
assert json.load(sys.stdin)["input"] == {{"body": "p" * {input_size} + " café"}}
sys.stdout.buffer.write({DUPLEX_RESPONSE!r})
"""
    adapter = AgentWakeupAdapterConfig(
        agent_id=request.agent_id,
        adapter_type="process",
        config={
            "command": [sys.executable, "-c", source],
            "contract_version": "1.0",
            "timeout_sec": 2,
        },
    )
    runner = ControlPlaneAgentRunner(repo=object())
    async with asyncio.timeout(6):
        if overflows:
            with pytest.raises(AgentWakeupError, match="^executor_output_limit_exceeded$") as error:
                await runner._execute_process(adapter, request.model_dump())
            assert error.value.status_code == 502
        else:
            result = await runner._execute_process(adapter, request.model_dump())
            assert result["status"] == "ok"
            assert result["summary"] == "The executor read the complete request."
