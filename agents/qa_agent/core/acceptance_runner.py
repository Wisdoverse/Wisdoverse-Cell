"""Run the acceptance framework in an asynchronous subprocess."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from shared.control_plane.agent_catalog import get_runtime_module
from shared.utils.logger import get_logger

from .config import QACoreConfig
from .source_ports import VerifiedDeliverySource

logger = get_logger("qa_agent.runner")

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
RUNNER_SCRIPT = str(PROJECT_ROOT / ".acceptance" / "runner.py")


class AcceptanceRunnerService:
    """Runs .acceptance/runner.py via async subprocess."""

    def __init__(
        self,
        timeout: int | None = None,
        config: QACoreConfig | None = None,
    ):
        self._config = config or QACoreConfig()
        self._timeout = timeout or self._config.runner_timeout_seconds

    async def run_delivery_source(self, source: VerifiedDeliverySource) -> dict:
        """Check source data with the installed runner and configuration."""
        with TemporaryDirectory(prefix="cell-qa-source-") as tmp_dir:
            root = (Path(tmp_dir) / "source").resolve()
            inventory = Path(tmp_dir) / "inventory.json"
            inventory.write_text(json.dumps(source.inventory))
            for name, content in source.files.items():
                path = root / name
                if not path.resolve().is_relative_to(root) or path.suffix != ".py":
                    raise ValueError("Invalid delivery source path.")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            return await self._run(
                source.target,
                level="l0",
                mr_id=f"!{source.mr_iid}",
                source_args=["--source-root", str(root), "--source-inventory", str(inventory)],
            )

    async def run_json(
        self,
        agent_name: str,
        *,
        level: str = "all",
        diff_ref: str | None = None,
        mr_id: str = "",
    ) -> dict:
        """Run acceptance checks and return parsed JSON report."""
        runtime = get_runtime_module(agent_name.replace("_", "-"))
        if runtime is None or not runtime.implemented:
            return self._error_report("Unknown QA runtime target.")
        return await self._run(
            runtime.package_path.replace(".", "/"), level=level, diff_ref=diff_ref, mr_id=mr_id
        )

    async def _run(
        self, target: str, *, level: str, diff_ref: str | None = None,
        mr_id: str = "", source_args: list[str] | None = None,
    ) -> dict:
        args = [
            sys.executable,
            RUNNER_SCRIPT,
            "--target",
            target,
            "--level",
            level,
            "--format",
            "both",
        ]
        if source_args:
            args.extend(source_args)
        if diff_ref is not None:
            args.append(f"--diff={diff_ref}")
        if mr_id:
            args.extend(["--mr-id", mr_id])

        logger.info("runner_start", target=target, level=level)

        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=PROJECT_ROOT,
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=self._timeout,
            )
            stdout_str = stdout_bytes.decode(errors="replace")
            stderr_str = stderr_bytes.decode(errors="replace")
            exit_code = proc.returncode or 0

            try:
                report = json.loads(stdout_str)
                if not isinstance(report, dict) or not isinstance(report.get("summary"), dict):
                    raise ValueError("Invalid acceptance report.")
            except ValueError:
                logger.error("runner_parse_failed", exit_code=exit_code)
                return self._error_report(
                    f"JSON parse failed: {stderr_str[:200]}",
                    exit_code=exit_code,
                    stdout=stdout_str[:1000],
                    stderr=stderr_str[:1000],
                )

            if exit_code != 0 and report["summary"].get("l0_gate") == "PASS":
                return self._error_report("Runner exited unsuccessfully after reporting PASS.", exit_code=exit_code)

            report["exit_code"] = exit_code
            if exit_code != 0:
                report["stdout"] = stdout_str[:2000]
            if stderr_str.strip():
                report["stderr"] = stderr_str[:2000]

            logger.info(
                "runner_complete",
                target=target,
                l0=report.get("summary", {}).get("l0_gate"),
                exit_code=exit_code,
                duration=report.get("duration_seconds"),
            )
            return report

        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            raise
        except asyncio.TimeoutError:
            logger.error(
                "runner_timeout",
                target=target,
                timeout=self._timeout,
            )
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass  # Process already exited
            except Exception as e:
                logger.warning("runner_kill_failed", error=str(e), error_type=type(e).__name__)
            return self._error_report(
                f"Runner timed out after {self._timeout}s",
                duration=float(self._timeout),
            )
        except (OSError, FileNotFoundError) as e:
            logger.error("runner_exec_failed", target=target, error=str(e))
            return self._error_report(f"Runner execution failed: {e}")
        except Exception as e:
            logger.error(
                "runner_unexpected_error",
                target=target,
                error=str(e),
                error_type=type(e).__name__,
            )
            raise

    @staticmethod
    def _error_report(
        error: str,
        *,
        exit_code: int = -1,
        duration: float = 0,
        stdout: str | None = None,
        stderr: str | None = None,
    ) -> dict:
        report: dict = {
            "summary": {
                "l0_gate": "ERROR",
                "l1_check": "ERROR",
                "l2_report": "INFO",
                "total_checks": 0,
                "l0_failures": 0,
                "l1_warnings": 0,
            },
            "results": [],
            "duration_seconds": duration,
            "exit_code": exit_code,
            "error": error,
        }
        if stdout:
            report["stdout"] = stdout
        if stderr:
            report["stderr"] = stderr
        return report
