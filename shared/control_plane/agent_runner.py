"""Run frontend-created agent definitions through explicit adapters."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import httpx

from shared.config import settings
from shared.control_plane.adapter_registry import DEFAULT_ADAPTER_REGISTRY
from shared.control_plane.agent_operation_ports import ControlPlaneAgentOperationStore
from shared.control_plane.domain.agent_role import (
    AgentRole as AgentRoleAggregate,
)
from shared.control_plane.domain.agent_role import InvalidAgentRoleStatusError
from shared.control_plane.domain.agent_wakeup_adapter import AgentWakeupAdapterConfig
from shared.control_plane.domain.execution_policy import ExecutionDenied, bounded_cost
from shared.control_plane.domain.executor_contract import ExecutorResponse
from shared.control_plane.domain.lifecycle.agent_run_lifecycle import (
    complete_agent_wakeup_run,
    fail_agent_wakeup_run,
    start_agent_wakeup_run,
)
from shared.control_plane.execution_ports import ExecutionGovernanceStore, ExecutionTicket
from shared.control_plane.models import AgentRunStatus
from shared.control_plane.operator_auth import current_operator
from shared.core.ids import IDPrefix, generate_id
from shared.core.native_executor import request_digest
from shared.protocols.executor import ExecutorRequest
from shared.schemas.event import EventTypes
from shared.utils.logger import get_logger

logger = get_logger("control_plane.agent_runner")

_MAX_STDIO_CHARS = 20_000
_MAX_PROCESS_TIMEOUT_SECONDS = 900


class AgentWakeupError(Exception):
    """Raised when a control-plane agent definition cannot be woken."""

    def __init__(
        self,
        detail: str,
        *,
        status_code: int = 400,
        error_category: str = "wakeup_error",
        run_id: str | None = None,
        replay: bool = False,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.error_category = error_category
        self.run_id = run_id
        self.replay = replay


class _FailedExecutorResult(AgentWakeupError):
    def __init__(self, adapter: str, result: ExecutorResponse) -> None:
        super().__init__(f"{adapter}_executor_failed", status_code=502)
        self.cost_usd = result.cost_usd
        self.cost_is_estimate = result.cost_is_estimate


@dataclass(frozen=True)
class AgentWakeupResult:
    run_id: str
    output: dict[str, Any]
    evidence_artifact_id: str | None = None
    replay: bool = False


def _truncate(value: str) -> str:
    if len(value) <= _MAX_STDIO_CHARS:
        return value
    return value[:_MAX_STDIO_CHARS] + "\n...[truncated]"


class ControlPlaneAgentRunner:
    """Executes a persisted AgentRole through its configured adapter."""

    def __init__(self, repo: ControlPlaneAgentOperationStore) -> None:
        self._repo = repo
        self._governance: ExecutionGovernanceStore | None = getattr(
            repo, "execution_governance", None
        )
        self._ticket: ExecutionTicket | None = None

    async def wake(
        self,
        agent: Any,
        *,
        input_payload: dict[str, Any] | None = None,
        actor_id: str = "api",
        trace_id: str | None = None,
        goal_id: str | None = None,
        work_item_id: str | None = None,
        trigger: str = "manual_wakeup",
        idempotency_key: str | None = None,
        namespace: str = "",
        scheduled_heartbeat: bool = False,
        require_open_work_item: bool = False,
    ) -> AgentWakeupResult:
        principal = current_operator()
        if principal is not None:
            actor_id = principal.actor_id
        try:
            role = AgentRoleAggregate.from_record(agent)
            is_runnable = role.is_runnable
        except InvalidAgentRoleStatusError as exc:
            raise AgentWakeupError(
                "invalid_agent_status",
                status_code=409,
                error_category="execution_denied",
            ) from exc
        if not is_runnable:
            raise AgentWakeupError(
                "agent_not_runnable",
                status_code=409,
                error_category="execution_denied",
            )
        if (require_open_work_item or namespace) and self._governance is None:
            raise AgentWakeupError(
                "execution_governance_unavailable",
                status_code=503,
                error_category="execution_denied",
            )

        run_id = generate_id(IDPrefix.AGENT_RUN)
        if (
            trace_id is None and trigger == "work_item_run"
            and agent.agent_id == "requirement-manager"
            and (input_payload or {}).get("action") == "ingest"
        ):
            trace_id = run_id
        ticket: ExecutionTicket | None = None
        if self._governance is not None:
            work_owner = None
            if trigger == "work_item_run":
                work_snapshot = (input_payload or {}).get("work_item")
                if isinstance(work_snapshot, dict):
                    # Preserve the owner from the server-built snapshot before locking.
                    work_owner = (work_snapshot["owner_agent_id"], work_snapshot["owner_user_id"])
            try:
                ticket = await self._governance.claim(
                    agent,
                    run_id=run_id,
                    payload=input_payload or {},
                    work_item_id=work_item_id,
                    goal_id=goal_id,
                    actor_id=actor_id,
                    idempotency_key=idempotency_key or run_id,
                    namespace=namespace,
                    scheduled_heartbeat=scheduled_heartbeat,
                    work_owner=work_owner,
                    require_open_work_item=require_open_work_item,
                )
            except ExecutionDenied as exc:
                raise AgentWakeupError(
                    exc.reason,
                    status_code=exc.status_code,
                    error_category="execution_denied",
                    run_id=exc.run_id,
                ) from exc
            if ticket.replay:
                return await self._replay_wakeup(ticket.run_id)
            if ticket.heartbeat_payload is not None:
                input_payload = ticket.heartbeat_payload
        self._ticket = ticket

        run_record = await start_agent_wakeup_run(
            self._repo,
            agent,
            input_payload=input_payload,
            actor_id=actor_id,
            trace_id=trace_id,
            goal_id=goal_id,
            work_item_id=work_item_id,
            trigger=trigger,
            run_id=run_id,
        )
        run = run_record.run
        if self._governance is not None:
            # Persist both intent and RUNNING before any external side effect.
            await self._governance.checkpoint()

        failure: Exception | None = None
        cost = None
        estimated = True
        try:
            try:
                output = await self._execute_adapter(
                    agent,
                    run_id=run.run_id,
                    input_payload=input_payload or {},
                    trace_id=trace_id,
                    goal_id=goal_id,
                    work_item_id=work_item_id,
                )
            except _FailedExecutorResult as exc:
                failure = exc
                output = {"cost_usd": exc.cost_usd, "cost_is_estimate": exc.cost_is_estimate}
            if ticket is not None and self._governance is not None:
                estimated = "cost_usd" not in output or output.get("cost_is_estimate") is True
                reported_cost = bounded_cost(output.get("cost_usd", ticket.ceiling_usd))
                cost = max(reported_cost, ticket.ceiling_usd) if estimated else reported_cost
        except Exception as exc:
            failure = exc

        if ticket is not None and self._governance is not None:
            if cost is not None and cost > ticket.ceiling_usd:
                failure = AgentWakeupError(
                    "executor_cost_ceiling_exceeded",
                    status_code=502,
                    error_category="executor_contract",
                )
            try:
                if (
                    isinstance(failure, AgentWakeupError)
                    and failure.error_category == "uncertain_effects"
                ):
                    await self._governance.mark_uncertain(ticket)
                    raise failure
                # Unknown costs are charged at the reserved ceiling.
                await self._governance.settle(
                    ticket,
                    cost_usd=ticket.ceiling_usd if cost is None else cost,
                    failed=failure is not None,
                    estimated=cost is None or estimated,
                )
            except ExecutionDenied as exc:
                # The API commits wakeup errors to preserve ordinary failure evidence.
                await self._governance.rollback()
                raise AgentWakeupError(
                    exc.reason,
                    status_code=exc.status_code,
                    error_category="execution_denied",
                    run_id=ticket.run_id,
                ) from exc

        if failure is not None:
            if isinstance(failure, AgentWakeupError):
                error_category, error_message = failure.error_category, failure.detail
            else:
                error_category, error_message = type(failure).__name__, str(failure)
            await fail_agent_wakeup_run(
                self._repo,
                agent,
                run_id=run.run_id,
                input_event=run_record.input_event,
                actor_id=actor_id,
                trace_id=trace_id,
                goal_id=goal_id,
                work_item_id=work_item_id,
                trigger=trigger,
                error_category=error_category,
                error_message=error_message,
                cancelled=error_category == "cancelled",
            )
            if scheduled_heartbeat and self._governance is not None:
                await self._governance.checkpoint()
            if isinstance(failure, AgentWakeupError):
                raise failure
            raise AgentWakeupError(
                "agent_wakeup_failed",
                status_code=502,
                error_category=error_category,
            ) from failure

        evidence_artifact_id = await complete_agent_wakeup_run(
            self._repo,
            agent,
            run_id=run.run_id,
            input_event=run_record.input_event,
            output=output,
            actor_id=actor_id,
            trace_id=trace_id,
            goal_id=goal_id,
            work_item_id=work_item_id,
            trigger=trigger,
        )
        if scheduled_heartbeat and self._governance is not None:
            await self._governance.checkpoint()
        return AgentWakeupResult(
            run_id=run.run_id,
            output=output,
            evidence_artifact_id=evidence_artifact_id,
        )

    async def _replay_wakeup(self, run_id: str) -> AgentWakeupResult:
        existing = await self._repo.get_agent_run(run_id)
        if existing is None:
            raise AgentWakeupError("execution_recovery_required", status_code=409, replay=True)
        if existing.status != AgentRunStatus.SUCCEEDED:
            raise AgentWakeupError("previous_attempt_failed", status_code=409, replay=True)
        completion = existing.output_events[-1] if existing.output_events else {}
        payload = completion.get("payload", {})
        output = payload.get("output", {}) if isinstance(payload, dict) else None
        if not isinstance(output, dict):
            raise AgentWakeupError("execution_recovery_required", status_code=409, replay=True)
        metadata = completion.get("metadata")
        evidence_id = None
        if (
            completion.get("event_type") == EventTypes.AGENT_WAKEUP_COMPLETED
            and isinstance(metadata, dict)
        ):
            stored_id = metadata.get("evidence_artifact_id")
            if isinstance(stored_id, str) and stored_id.strip():
                evidence_id = stored_id
        return AgentWakeupResult(
            run_id=run_id,
            output=output,
            evidence_artifact_id=evidence_id,
            replay=True,
        )

    async def _execute_adapter(
        self,
        agent: Any,
        *,
        run_id: str,
        input_payload: dict[str, Any],
        trace_id: str | None,
        goal_id: str | None,
        work_item_id: str | None,
    ) -> dict[str, Any]:
        adapter_config = AgentWakeupAdapterConfig.from_agent_role(agent)
        if not DEFAULT_ADAPTER_REGISTRY.is_registered(adapter_config.adapter_type):
            raise AgentWakeupError(
                "unsupported_adapter_type",
                status_code=400,
                error_category="unsupported_adapter",
            )

        request = {
            "schema_version": "1.0",
            "company_id": agent.company_id,
            "action": adapter_config.action(),
            "agent_id": agent.agent_id,
            "run_id": run_id,
            "trace_id": trace_id,
            "goal_id": goal_id,
            "work_item_id": work_item_id,
            "input": input_payload,
            "max_cost_usd": float(self._ticket.ceiling_usd) if self._ticket else 0,
        }

        if adapter_config.adapter_type == "builtin":
            return {
                "status": "recorded",
                "summary": (f"{agent.display_name} wakeup was recorded by the control plane."),
                "agent_kind": agent.agent_kind,
                "role": agent.role,
                "title": agent.title,
                "capabilities": list(agent.capabilities or []),
                "responsibilities": list(agent.responsibilities or []),
            }
        if adapter_config.adapter_type == "http":
            return await self._execute_http(adapter_config, request)
        if DEFAULT_ADAPTER_REGISTRY.is_local(adapter_config.adapter_type):
            if not settings.control_plane_local_adapter_enabled:
                raise AgentWakeupError(
                    "local_adapter_disabled",
                    status_code=403,
                    error_category="adapter_disabled",
                )
            if (
                adapter_config.allowlist_key()
                not in settings.control_plane_local_adapter_allowlist_entries
            ):
                raise AgentWakeupError(
                    "local_adapter_not_allowlisted",
                    status_code=403,
                    error_category="adapter_not_allowlisted",
                )
            return await self._execute_process(adapter_config, request)
        raise AgentWakeupError("unsupported_adapter_type", status_code=400)

    async def _execute_http(
        self,
        adapter_config: AgentWakeupAdapterConfig,
        request: dict[str, Any],
    ) -> dict[str, Any]:
        base_url = adapter_config.string_value("base_url", "url", "endpoint")
        if not base_url:
            raise AgentWakeupError(
                "http_adapter_base_url_required",
                status_code=400,
                error_category="adapter_config_error",
            )
        allowlist = {
            value.strip().rstrip("/")
            for value in settings.control_plane_http_adapter_allowlist.split(",")
            if value.strip()
        }
        if base_url.rstrip("/") not in allowlist:
            raise AgentWakeupError(
                "http_adapter_endpoint_not_allowlisted",
                status_code=403,
                error_category="adapter_not_allowlisted",
            )
        path = adapter_config.string_value("path") or "/agent/request"
        endpoint = path if path.startswith("/") else f"/{path}"
        url = base_url.rstrip("/") + endpoint
        native_intake = (
            settings.delivery_handoff_enabled
            and base_url.rstrip("/") == settings.delivery_native_rm_base_url.rstrip("/")
            and endpoint == "/api/v1/executor/requests"
            and adapter_config.config.get("contract_version") == "1.0"
            and request["agent_id"] == "requirement-manager"
            and request["input"].get("action") == "ingest"
        )
        native_request_hash = (
            request_digest(ExecutorRequest.model_validate(request)) if native_intake else None
        )
        timeout = adapter_config.http_timeout_seconds()
        headers = {}
        headers["Idempotency-Key"] = str(request["run_id"])
        if adapter_config.config.get("contract_version") == "1.0":
            headers["X-Executor-Contract"] = "1.0"
        if settings.internal_service_key:
            headers["X-Internal-Key"] = settings.internal_service_key
        if native_intake and settings.pm_api_key:
            headers["X-API-Key"] = settings.pm_api_key
        if request.get("trace_id"):
            headers["X-Trace-ID"] = str(request["trace_id"])
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                async with client.stream("POST", url, json=request, headers=headers) as response:
                    if response.status_code >= 500:
                        raise AgentWakeupError(
                            "executor_effects_uncertain",
                            status_code=409,
                            error_category="uncertain_effects",
                        )
                    response.raise_for_status()
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > 1_000_000:
                            raise AgentWakeupError(
                                "executor_output_limit_exceeded",
                                status_code=409,
                                error_category="uncertain_effects",
                            )
                    try:
                        body = (
                            json.loads(content)
                            if "application/json" in response.headers.get("content-type", "")
                            else {"text": content.decode(errors="replace")}
                        )
                    except (ValueError, RecursionError) as exc:
                        raise AgentWakeupError(
                            "executor_contract_invalid",
                            status_code=409,
                            error_category="uncertain_effects",
                        ) from exc
        except (httpx.TransportError, httpx.DecodingError) as exc:
            raise AgentWakeupError(
                "executor_effects_uncertain", status_code=409, error_category="uncertain_effects"
            ) from exc
        if adapter_config.config.get("contract_version") == "1.0":
            try:
                result = ExecutorResponse.model_validate(body)
            except ValueError as exc:
                raise AgentWakeupError(
                    "executor_contract_invalid", status_code=409, error_category="uncertain_effects"
                ) from exc
            if result.status == "failed":
                raise _FailedExecutorResult("http", result)
            if native_request_hash is not None:
                receipt = result.output.get("executor_receipt")
                if (
                    result.status != "recorded"
                    or not isinstance(receipt, dict)
                    or receipt.get("request_hash") != native_request_hash
                ):
                    raise AgentWakeupError(
                        "native_intake_receipt_mismatch",
                        status_code=409,
                        error_category="uncertain_effects",
                    )
            return {
                "status": "ok" if result.status == "succeeded" else "recorded",
                "adapter": "http",
                "cost_usd": result.cost_usd,
                "cost_is_estimate": result.cost_is_estimate,
                "summary": result.summary,
                "response": result.output,
                "artifact_references": result.artifact_references,
                **({"native_request_hash": native_request_hash} if native_request_hash else {}),
            }
        return {
            "status": "recorded",
            "adapter": "http",
            "response": body,
            "summary": body.get("status") if isinstance(body, dict) else "ok",
        }

    async def _execute_process(
        self,
        adapter_config: AgentWakeupAdapterConfig,
        request: dict[str, Any],
    ) -> dict[str, Any]:
        command = adapter_config.command()
        if not command:
            raise AgentWakeupError(
                "local_adapter_command_required",
                status_code=400,
                error_category="adapter_config_error",
            )
        cwd = adapter_config.string_value("cwd", "working_directory")
        if cwd:
            raise AgentWakeupError("local_adapter_custom_workspace_forbidden", status_code=403)
        workspace = tempfile.TemporaryDirectory(prefix="cell-execution-")
        cwd = workspace.name
        timeout = adapter_config.process_timeout_seconds(
            max_seconds=_MAX_PROCESS_TIMEOUT_SECONDS,
        )
        stdin_payload = json.dumps(request, ensure_ascii=False).encode()
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=cwd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={"PATH": os.defpath, "LANG": "C.UTF-8", "HOME": cwd},
                start_new_session=True,
            )
        except BaseException:
            workspace.cleanup()
            raise

        def signal_process_group(signum: signal.Signals) -> None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signum)

        stdin = process.stdin
        assert stdin is not None and process.stdout is not None and process.stderr is not None

        async def feed_stdin() -> None:
            try:
                if not stdin.is_closing():
                    stdin.write(stdin_payload)
                    await stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                # An executor can produce its result and exit before reading stdin.
                pass
            finally:
                stdin.close()

        async def read_bounded(stream: asyncio.StreamReader) -> bytes:
            chunks = bytearray()
            while chunk := await stream.read(8192):
                chunks.extend(chunk)
                if len(chunks) > 1_000_000:
                    raise AgentWakeupError("executor_output_limit_exceeded", status_code=502)
            return bytes(chunks)

        tasks = (
            asyncio.create_task(feed_stdin()),
            asyncio.create_task(read_bounded(process.stdout)),
            asyncio.create_task(read_bounded(process.stderr)),
            asyncio.create_task(process.wait()),
        )
        communication = asyncio.gather(*tasks)
        poll: asyncio.Task[str] | None = None
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            paused = False
            async with asyncio.timeout_at(deadline):
                while not communication.done():
                    if loop.time() >= deadline:
                        raise asyncio.TimeoutError
                    if self._ticket and self._governance:
                        poll = asyncio.create_task(self._governance.control_action(self._ticket))
                        await asyncio.wait((poll, communication), return_when=asyncio.FIRST_COMPLETED)
                        if not poll.done() and communication.exception() is not None:
                            await communication
                        # Stop the process before waiting for a cancelled poll to release its session.
                        action = await asyncio.shield(poll)
                        poll = None
                        if action == "terminate":
                            raise AgentWakeupError(
                                "execution_terminated", status_code=409, error_category="cancelled"
                            )
                        if communication.done():
                            break
                        if loop.time() >= deadline:
                            raise asyncio.TimeoutError
                        if action == "pause" and not paused:
                            signal_process_group(signal.SIGSTOP)
                            paused = True
                        elif action == "resume" and paused:
                            signal_process_group(signal.SIGCONT)
                            paused = False
                    await asyncio.wait({communication}, timeout=0.25)
                _, stdout, stderr, _ = await communication
                if loop.time() >= deadline:
                    raise asyncio.TimeoutError
        except BaseException as exc:
            # Descendants can hold the output pipes open after the group leader exits.
            signal_process_group(signal.SIGKILL)
            poll_cleanup = None
            if poll is not None:
                poll.cancel()
                poll_cleanup = asyncio.gather(poll, return_exceptions=True)
            # A paused output pipe can block wait() after the leader exits.
            stdin.close()
            if stdin.transport.get_write_buffer_size():
                stdin.transport.abort()
            for fd in (1, 2):
                pipe = process._transport.get_pipe_transport(fd)
                if pipe is not None:
                    pipe.close()
            wait_cancellation = None
            while True:
                try:
                    await process.wait()
                    if poll_cleanup is not None:
                        await asyncio.shield(poll_cleanup)
                    break
                except asyncio.CancelledError as cancelled:
                    # Preserve cancellation after the process and poll stop.
                    wait_cancellation = cancelled
            if wait_cancellation is not None:
                raise wait_cancellation
            if isinstance(exc, asyncio.TimeoutError):
                raise AgentWakeupError(
                    "local_adapter_timeout",
                    status_code=504,
                    error_category="timeout",
                ) from exc
            raise
        finally:
            for task in tasks:
                task.cancel()
            try:
                await asyncio.gather(communication, *tasks, return_exceptions=True)
            finally:
                workspace.cleanup()

        output: dict[str, Any] = {
            "status": "ok" if process.returncode == 0 else "failed",
            "adapter": "process",
            "exit_code": process.returncode,
            "stdout": _truncate(stdout.decode(errors="replace")),
            "stderr": _truncate(stderr.decode(errors="replace")),
        }
        if process.returncode != 0:
            raise AgentWakeupError(
                "local_adapter_failed",
                status_code=502,
                error_category="process_failed",
            )
        if adapter_config.config.get("contract_version") == "1.0":
            try:
                result = ExecutorResponse.model_validate_json(stdout)
            except ValueError as exc:
                raise AgentWakeupError("executor_contract_invalid", status_code=502) from exc
            if result.status == "failed":
                raise _FailedExecutorResult("process", result)
            return {
                "status": "ok" if result.status == "succeeded" else "recorded",
                "adapter": "process",
                "cost_usd": result.cost_usd,
                "cost_is_estimate": result.cost_is_estimate,
                "summary": result.summary,
                "response": result.output,
                "artifact_references": result.artifact_references,
            }
        if not stdout.strip():
            output["status"] = "recorded"
        output["summary"] = (
            output["stdout"].strip().splitlines()[-1] if output["stdout"].strip() else "ok"
        )
        return output
