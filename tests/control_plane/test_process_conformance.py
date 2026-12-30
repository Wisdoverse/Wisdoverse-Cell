"""Fault and isolation checks for the bounded local process executor."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from shared.control_plane.agent_runner import AgentWakeupError, ControlPlaneAgentRunner
from shared.control_plane.domain.agent_wakeup_adapter import AgentWakeupAdapterConfig
from shared.control_plane.execution_ports import ExecutionTicket


def _process_config(*, source: str, timeout: int = 10) -> AgentWakeupAdapterConfig:
    return AgentWakeupAdapterConfig(
        agent_id="process-conformance",
        adapter_type="process",
        config={
            "command": [sys.executable, "-c", source],
            "timeout_sec": timeout,
        },
    )


def _pid_is_running(pid: int) -> bool:
    """Treat exited zombies as stopped; Linux exposes their state in /proc."""
    stat = Path(f"/proc/{pid}/stat")
    try:
        fields = stat.read_text(encoding="utf-8").split()
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        return False
    return len(fields) > 2 and fields[2] != "Z"


def test_process_reaped_during_stat_read_is_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    def read_reaped_process_stat(path: Path, **_kwargs: object) -> str:
        assert path == Path("/proc/12345/stat")
        raise ProcessLookupError

    monkeypatch.setattr(Path, "read_text", read_reaped_process_stat)
    assert not _pid_is_running(12345)


@pytest.mark.asyncio
async def test_process_executor_does_not_inherit_parent_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_name = "WISDOVERSE_PROCESS_TEST_SECRET"
    monkeypatch.setenv(secret_name, "parent-only-secret-value")
    runner = ControlPlaneAgentRunner(repo=object())
    result = await runner._execute_process(
        _process_config(source=f"import os; print(os.getenv({secret_name!r}, 'missing'))"),
        {"run_id": "run-secret-isolation"},
    )

    assert result["status"] == "ok"
    assert result["stdout"].strip() == "missing"
    assert "parent-only-secret-value" not in str(result)


@pytest.mark.asyncio
async def test_process_timeout_kills_the_entire_process_group_and_child(
    tmp_path: Path,
) -> None:
    child_pid_path = tmp_path / "child.pid"
    child_effect_path = tmp_path / "child-survived"
    child_source = (
        "import pathlib,time; time.sleep(1.4); "
        f"pathlib.Path({str(child_effect_path)!r}).write_text('survived')"
    )
    parent_source = (
        "import pathlib,subprocess,sys,time; "
        f"child=subprocess.Popen([sys.executable, '-c', {child_source!r}]); "
        f"pathlib.Path({str(child_pid_path)!r}).write_text(str(child.pid)); "
        "time.sleep(20)"
    )
    runner = ControlPlaneAgentRunner(repo=object())

    with pytest.raises(AgentWakeupError, match="local_adapter_timeout") as failure:
        await runner._execute_process(
            _process_config(source=parent_source, timeout=1),
            {"run_id": "run-process-timeout"},
        )

    assert failure.value.error_category == "timeout"
    child_pid = int(child_pid_path.read_text(encoding="utf-8"))
    await asyncio.sleep(0.6)
    assert not child_effect_path.exists()
    if Path("/proc").exists():
        assert not _pid_is_running(child_pid)


@pytest.mark.asyncio
async def test_process_pause_then_resume_holds_child_until_resumed(
    tmp_path: Path,
) -> None:
    done_path = tmp_path / "process-completed"
    source = (
        "import pathlib,time; time.sleep(0.35); "
        f"pathlib.Path({str(done_path)!r}).write_text('done'); print('complete')"
    )

    class PauseThenResume:
        calls = 0
        saw_done_while_paused: list[bool] = []

        async def control_action(self, _ticket: ExecutionTicket) -> str:
            self.calls += 1
            if self.calls <= 2:
                self.saw_done_while_paused.append(done_path.exists())
                return "pause"
            return "resume"

    runner = ControlPlaneAgentRunner(repo=object())
    governance = PauseThenResume()
    runner._ticket = ExecutionTicket(
        execution_id="execution-process-pause",
        run_id="run-process-pause",
        owner_id="process-owner",
        ceiling_usd=0,
    )
    runner._governance = governance
    result = await runner._execute_process(
        _process_config(source=source), {"run_id": "run-process-pause"}
    )

    assert result["status"] == "ok"
    assert result["stdout"].strip() == "complete"
    assert governance.calls >= 3
    assert governance.saw_done_while_paused == [False, False]
    assert done_path.read_text(encoding="utf-8") == "done"


@pytest.mark.asyncio
async def test_process_terminate_kills_child_and_reports_cancelled(
    tmp_path: Path,
) -> None:
    child_effect_path = tmp_path / "terminated-child-effect"
    child_source = (
        "import pathlib,time; time.sleep(1.0); "
        f"pathlib.Path({str(child_effect_path)!r}).write_text('survived')"
    )
    parent_source = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable, '-c', {child_source!r}]); "
        "time.sleep(20)"
    )

    class TerminateAfterStart:
        calls = 0

        async def control_action(self, _ticket: ExecutionTicket) -> str:
            self.calls += 1
            return "resume" if self.calls == 1 else "terminate"

    runner = ControlPlaneAgentRunner(repo=object())
    governance = TerminateAfterStart()
    runner._ticket = ExecutionTicket(
        execution_id="execution-process-terminate",
        run_id="run-process-terminate",
        owner_id="process-owner",
        ceiling_usd=0,
    )
    runner._governance = governance

    with pytest.raises(AgentWakeupError, match="execution_terminated") as failure:
        await runner._execute_process(
            _process_config(source=parent_source), {"run_id": "run-process-terminate"}
        )

    assert failure.value.error_category == "cancelled"
    assert governance.calls >= 2
    await asyncio.sleep(1.1)
    assert not child_effect_path.exists()


@pytest.mark.skipif(not Path("/proc/self/stat").is_file(), reason="Requires Linux process state")
@pytest.mark.parametrize(
    ("stop", "detail", "status_code", "category"),
    [
        ("timeout", "local_adapter_timeout", 504, "timeout"),
        ("terminate", "execution_terminated", 409, "cancelled"),
        ("cancel", None, None, None),
    ],
    ids=["timeout", "terminate", "cancel"],
)
@pytest.mark.asyncio
async def test_process_stop_kills_child_after_leader_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
    detail: str | None,
    status_code: int | None,
    category: str | None,
) -> None:
    child_pid_path = tmp_path / "child.pid"
    release_path = tmp_path / "release-child"
    child_effect_path = tmp_path / "child-survived"
    child_source = f"""
import time
from pathlib import Path

release = Path({str(release_path)!r})
deadline = time.monotonic() + 6
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
Path({str(child_effect_path)!r}).touch()
"""
    parent_source = (
        "import pathlib,subprocess,sys; "
        f"child=subprocess.Popen([sys.executable, '-c', {child_source!r}]); "
        f"pathlib.Path({str(child_pid_path)!r}).write_text(str(child.pid))"
    )
    spawn = asyncio.create_subprocess_exec

    async def spawn_with_exited_leader(*args, **kwargs):
        assert kwargs["start_new_session"]
        process = await spawn(*args, **kwargs)
        # The child holds the output pipes open after the leader exits.
        while process.returncode is None:
            await asyncio.sleep(0.01)
        assert process.returncode == 0
        child_pid = int(child_pid_path.read_text(encoding="utf-8"))
        assert os.getpgid(child_pid) == process.pid
        assert _pid_is_running(child_pid)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_with_exited_leader)
    started = asyncio.Event()

    class StopAfterStart:
        async def control_action(self, _ticket: ExecutionTicket) -> str:
            if started.is_set() and stop == "terminate":
                return "terminate"
            started.set()
            return "resume"

    run_id = f"run-process-orphan-{stop}"
    runner = ControlPlaneAgentRunner(repo=object())
    runner._ticket = ExecutionTicket(
        execution_id=f"execution-process-orphan-{stop}",
        run_id=run_id,
        owner_id="process-owner",
        ceiling_usd=0,
    )
    runner._governance = StopAfterStart()
    execution = asyncio.create_task(
        runner._execute_process(
            _process_config(source=parent_source, timeout=1 if stop == "timeout" else 10),
            {"run_id": run_id},
        )
    )
    try:
        if stop == "cancel":
            await asyncio.wait_for(started.wait(), timeout=4)
            execution.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(execution), timeout=4)
        else:
            with pytest.raises(AgentWakeupError) as failure:
                await asyncio.wait_for(asyncio.shield(execution), timeout=4)
            assert failure.value.detail == detail
            assert failure.value.status_code == status_code
            assert failure.value.error_category == category
    finally:
        release_path.touch()
        if not execution.done():
            execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)
        if child_pid_path.exists():
            child_pid = int(child_pid_path.read_text(encoding="utf-8"))
            async with asyncio.timeout(6):
                while _pid_is_running(child_pid):
                    await asyncio.sleep(0.01)

    assert not child_effect_path.exists(), f"Child survived {stop} after the group leader exited"


@pytest.mark.parametrize(
    ("stop", "cancel_waiter"),
    [("shutdown", True), ("repeat", True), ("repeat", False), ("overflow", False)],
)
@pytest.mark.asyncio
async def test_process_cleanup_waits_for_exit_during_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
    cancel_waiter: bool,
) -> None:
    waiter_started = asyncio.get_running_loop().create_future()
    killed = asyncio.Event()
    release_exit = asyncio.Event()
    process = Mock(
        returncode=None,
        stdin=Mock(drain=AsyncMock(), is_closing=Mock(return_value=False)),
        stdout=Mock(read=AsyncMock(return_value=b"x" * 1_000_001 if stop == "overflow" else b"")),
        stderr=Mock(read=AsyncMock(return_value=b"")),
    )
    spawn = AsyncMock(return_value=process)

    async def wait_for_exit() -> int:
        if not waiter_started.done():
            waiter_started.set_result(asyncio.current_task())
        await release_exit.wait()
        assert Path(spawn.call_args.kwargs["cwd"]).is_dir()
        process.returncode = -signal.SIGKILL
        return process.returncode

    process.wait = wait_for_exit
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(os, "killpg", lambda _pid, _sig: killed.set())
    runner = ControlPlaneAgentRunner(repo=object())
    execution = asyncio.create_task(
        runner._execute_process(_process_config(source="pass"), {"run_id": "run-process-loop-shutdown"})
    )
    waiter = await asyncio.wait_for(waiter_started, timeout=4)
    assert waiter is not None and waiter is not execution
    if stop != "overflow":
        execution.cancel()
    if cancel_waiter:
        waiter.cancel()
    try:
        await asyncio.wait_for(killed.wait(), timeout=4)
        if stop != "shutdown":
            assert execution.cancel()
    finally:
        release_exit.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.shield(execution), timeout=4)
    assert process.returncode == -signal.SIGKILL
    assert not Path(spawn.call_args.kwargs["cwd"]).exists()


@pytest.mark.asyncio
async def test_process_can_exit_successfully_while_pause_is_polled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned = None
    spawn = asyncio.create_subprocess_exec

    async def capture_process(*args, **kwargs):
        nonlocal spawned
        spawned = await spawn(*args, **kwargs)
        return spawned

    class PauseAfterExit:
        async def control_action(self, _ticket: ExecutionTicket) -> str:
            assert spawned is not None
            assert await asyncio.wait_for(spawned.wait(), timeout=4) == 0
            return "pause"

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_process)
    runner = ControlPlaneAgentRunner(repo=object())
    runner._ticket = ExecutionTicket(
        execution_id="execution-pause-exit",
        run_id="run-pause-exit",
        owner_id="process-owner",
        ceiling_usd=0,
    )
    runner._governance = PauseAfterExit()
    result = await runner._execute_process(
        _process_config(source="print('complete')"), {"run_id": "run-pause-exit"}
    )
    assert result["status"] == "ok"
    assert result["stdout"].strip() == "complete"


@asynccontextmanager
async def _polled_process(monkeypatch, release, output, timeout, control, observe=None):
    source = f"""
from pathlib import Path
from time import sleep

while not Path({str(release)!r}).exists():
    sleep(0.01)
{output}
"""
    spawn = asyncio.create_subprocess_exec
    spawned = asyncio.get_running_loop().create_future()

    async def capture_process(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        spawned.set_result((process, Path(kwargs["cwd"])))
        if observe is not None:
            observe(process)
        return process

    class Governance:
        async def control_action(self, _ticket: ExecutionTicket) -> str:
            process, _ = spawned.result()
            return await control(process)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_process)
    runner = ControlPlaneAgentRunner(repo=object())
    runner._ticket = ExecutionTicket(
        execution_id="execution-process-poll",
        run_id="run-process-poll",
        owner_id="process-owner",
        ceiling_usd=0,
    )
    runner._governance = Governance()
    execution = asyncio.create_task(
        runner._execute_process(_process_config(source=source, timeout=timeout), {"run_id": "run-process-poll"})
    )
    try:
        yield execution, spawned
    finally:
        if not execution.done():
            execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)
        if spawned.done():
            process, _ = spawned.result()
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()


@pytest.mark.parametrize(
    ("action", "stall_cleanup"),
    [("pause", False), ("resume", False), (None, False), (None, True)],
    ids=["late-pause", "late-resume", "pending", "pending-cleanup"],
)
@pytest.mark.asyncio
async def test_process_deadline_covers_control_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str | None, stall_cleanup: bool
) -> None:
    release = tmp_path / "allow-process-output"
    loop = asyncio.get_running_loop()
    real_time = loop.time
    clock_offset = 0.0
    monkeypatch.setattr(loop, "time", lambda: real_time() + clock_offset)
    polling = asyncio.Event()
    returned = asyncio.Event()
    poll_cancelled = asyncio.Event()
    release_cleanup = asyncio.Event()

    async def delayed_control(process: asyncio.subprocess.Process) -> str:
        nonlocal clock_offset
        polling.set()
        try:
            if action is None:
                await asyncio.Future()
                raise AssertionError("The blocked poll has no result")
            assert await process.wait() == 0
            clock_offset = 2.0
            returned.set()
            return action
        except asyncio.CancelledError:
            poll_cancelled.set()
            if stall_cleanup:
                await release_cleanup.wait()
                return "resume"
            raise

    async with _polled_process(monkeypatch, release, 'print("complete")', 1, delayed_control) as (execution, spawned):
        try:
            await asyncio.wait_for(polling.wait(), timeout=4)
            process, workspace = spawned.result()
            assert process.returncode is None
            if action is None:
                clock_offset = 2.0
            else:
                release.touch()
            if stall_cleanup:
                await asyncio.wait_for(poll_cancelled.wait(), timeout=4)
                assert await asyncio.wait_for(process.wait(), timeout=4) == -signal.SIGKILL
                assert not execution.done()
                assert workspace.is_dir()
                release_cleanup.set()
            with pytest.raises(AgentWakeupError, match="local_adapter_timeout") as failure:
                await asyncio.wait_for(asyncio.shield(execution), timeout=4)
            assert failure.value.status_code == 504
            assert failure.value.error_category == "timeout"
            assert process.returncode is not None
            assert not workspace.exists()
            if action is None:
                assert poll_cancelled.is_set()
                assert process.returncode == -signal.SIGKILL
            else:
                assert returned.is_set()
                assert process.returncode == 0
        finally:
            release_cleanup.set()


@pytest.mark.parametrize("stream_name", ["stdout", "stderr"])
@pytest.mark.asyncio
async def test_process_output_limit_interrupts_pending_control_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream_name: str
) -> None:
    release = tmp_path / "allow-process-output"
    source = f"""
import signal
import sys

output = getattr(sys, {stream_name!r}).buffer
output.write(b"x" * 1_000_001)
output.flush()
signal.pause()
"""
    crossed_limit = asyncio.Event()
    poll_finished = asyncio.Event()

    def observe_pipe(process: asyncio.subprocess.Process) -> None:
        stream = getattr(process, stream_name)
        assert stream is not None
        read = stream.read
        seen = 0

        async def observe_read(size: int) -> bytes:
            nonlocal seen
            chunk = await read(size)
            seen += len(chunk)
            if seen > 1_000_000:
                crossed_limit.set()
            return chunk

        monkeypatch.setattr(stream, "read", observe_read)

    async def blocked_control(_process: asyncio.subprocess.Process) -> str:
        release.touch()
        try:
            await asyncio.Future()
        finally:
            poll_finished.set()
        raise AssertionError("The blocked poll has no result")

    async with _polled_process(monkeypatch, release, source, 5, blocked_control, observe_pipe) as (execution, spawned):
        await asyncio.wait_for(crossed_limit.wait(), timeout=4)
        with pytest.raises(AgentWakeupError, match="^executor_output_limit_exceeded$") as failure:
            await asyncio.wait_for(asyncio.shield(execution), timeout=6)
        assert failure.value.status_code == 502
        assert poll_finished.is_set()
        process, workspace = spawned.result()
        assert process.returncode == -signal.SIGKILL
        assert not workspace.exists()
