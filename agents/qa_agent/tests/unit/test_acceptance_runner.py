"""Unit tests for AcceptanceRunnerService."""

import asyncio
import json
import shutil
import subprocess
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
import yaml

from agents.qa_agent.core import acceptance_runner
from agents.qa_agent.core.acceptance_runner import AcceptanceRunnerService
from agents.qa_agent.core.config import QACoreConfig
from shared.core.qa_acceptance import is_qa_acceptance_passed


@pytest.fixture
def runner():
    return AcceptanceRunnerService()


class TestRunJson:
    @pytest.mark.asyncio
    async def test_successful_run_returns_parsed_report(self, runner):
        report = {"summary": {"l0_gate": "PASS"}, "results": [], "duration_seconds": 1.5}
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(json.dumps(report).encode(), b""))
        mock_proc.returncode = 0

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            result = await runner.run_json("pjm_agent", level="l0")

        assert result["summary"]["l0_gate"] == "PASS"
        assert result["exit_code"] == 0

    @pytest.mark.asyncio
    async def test_l0_fail_returns_exit_code_1(self, runner):
        report = {
            "summary": {"l0_gate": "FAIL", "l0_failures": 2},
            "results": [{"level": "L0", "status": "FAIL", "check": "secrets"}],
            "duration_seconds": 3.0,
        }
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(json.dumps(report).encode(), b""))
        mock_proc.returncode = 1

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            result = await runner.run_json("pjm_agent")

        assert result["summary"]["l0_gate"] == "FAIL"
        assert result["exit_code"] == 1

    @pytest.mark.asyncio
    async def test_invalid_json_returns_error(self, runner):
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(b"not json", b"some error"))
        mock_proc.returncode = 1

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            result = await runner.run_json("pjm_agent")

        assert result["summary"]["l0_gate"] == "ERROR"
        assert "error" in result
        assert "JSON parse failed" in result["error"]

    @pytest.mark.asyncio
    async def test_timeout_returns_error_and_reaps_child(self):
        runner = AcceptanceRunnerService(config=QACoreConfig(runner_timeout_seconds=37))
        mock_proc = MagicMock()
        mock_proc.communicate = AsyncMock()
        mock_proc.wait = AsyncMock()

        async def expire(communication, *, timeout):
            communication.close()
            assert timeout == 37
            raise asyncio.TimeoutError

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            patch.object(acceptance_runner.asyncio, "wait_for", side_effect=expire) as wait_for,
        ):
            result = await runner.run_json("pjm_agent")

        wait_for.assert_awaited_once()
        assert mock_proc.mock_calls == [call.communicate(), call.kill(), call.wait()]
        mock_proc.wait.assert_awaited_once()
        assert result["summary"]["l0_gate"] == "ERROR"
        assert result["error"] == "Runner timed out after 37s"

    @pytest.mark.asyncio
    async def test_diff_ref_passed_to_command(self, runner):
        report = {"summary": {"l0_gate": "PASS"}, "results": [], "duration_seconds": 0}
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(json.dumps(report).encode(), b""))
        mock_proc.returncode = 0

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
            await runner.run_json("pjm_agent", diff_ref="origin/main")

        call_args = mock_exec.call_args[0]
        assert "--diff=origin/main" in call_args


@pytest.mark.parametrize(
    ("runtime", "target"),
    [
        ("dev-agent", "agents/dev_agent"),
        ("pjm_agent", "agents/pjm_agent"),
        ("sync-module", "shared/capabilities/sync"),
        ("sync_agent", "shared/capabilities/sync"),
        ("analysis_module", "shared/capabilities/analysis"),
        ("evolution-agent", "shared/capabilities/evolution"),
        ("channel_gateway", "services/gateways/channel"),
        ("coordinator", "services/orchestration/coordinator"),
    ],
)
@pytest.mark.asyncio
async def test_runtime_catalog_maps_supported_targets(runner, runtime, target):
    proc = AsyncMock(returncode=0)
    proc.communicate.return_value = (b'{"summary": {}}', b"")
    with patch("asyncio.create_subprocess_exec", return_value=proc) as spawn:
        await runner.run_json(runtime, level="l0")
    args = spawn.call_args.args
    assert args[args.index("--target") + 1] == target


@pytest.mark.parametrize("runtime", ["missing-agent", "cto", "../shared", "agents/dev_agent"])
@pytest.mark.asyncio
async def test_unknown_targets_cannot_start_subprocess(runner, runtime):
    with patch("asyncio.create_subprocess_exec") as spawn:
        report = await runner.run_json(runtime, level="l0")
    spawn.assert_not_called()
    assert report["summary"]["l0_gate"] == "ERROR"


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    shutil.copytree(acceptance_runner.PROJECT_ROOT / ".acceptance", tmp_path / ".acceptance")
    shutil.copy(acceptance_runner.PROJECT_ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    monkeypatch.setattr(acceptance_runner, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(acceptance_runner, "RUNNER_SCRIPT", str(tmp_path / ".acceptance/runner.py"))

    dev = tmp_path / "agents/dev_agent"
    (dev / "tests").mkdir(parents=True)
    (dev / "app.py").write_text("answer = 1\n")
    (dev / "tests/__init__.py").touch()
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared/other.py").write_text("answer = 2\n")

    def git(*args):
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    git("init", "-b", "main")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "-c",
        "commit.gpgsign=false", "commit", "-m", "Add acceptance fixture")
    return tmp_path


@pytest.mark.parametrize("ref", [None, "HEAD", "main...HEAD"])
@pytest.mark.asyncio
async def test_real_target_returns_json_and_markdown_from_one_run(runner, checkout, ref):
    # This failing control sits outside the requested scope.
    (checkout / "shared/other.py").write_text("missing_name\n")
    (checkout / "agents/dev_agent/app.py").write_text("answer = 3\n")
    report = await runner.run_json("dev-agent", level="l0", diff_ref=ref, mr_id="!12")

    assert report["target"] == "agents/dev_agent"
    assert report["mr_id"] == "!12"
    assert report["exit_code"] == 0
    assert is_qa_acceptance_passed(report["summary"])
    assert any(result["check"] == "ruff_check" and result["status"] == "PASS"
               for result in report["results"])
    assert "**L0 GATE**: PASS" in report["markdown"]
    assert "**Target**: `agents/dev_agent`" in report["markdown"]


@pytest.mark.parametrize(
    ("source", "checker_available", "gate", "exit_code"),
    [
        ("answer = 3\n", True, "PASS", 0),
        ("missing_name\n", True, "FAIL", 1),
        ("answer = 3\n", False, "ERROR", 2),
    ],
)
@pytest.mark.asyncio
async def test_real_l0_requires_the_installed_checker_to_complete(
    runner, checkout, monkeypatch, source, checker_available, gate, exit_code,
):
    (checkout / "ruff.toml").write_text('force-exclude = true\nexclude = ["agents"]\n')
    (checkout / "agents/dev_agent/app.py").write_text(source)
    if not checker_available:
        monkeypatch.setenv("PATH", str(checkout))

    report = await runner.run_json("dev-agent", level="l0")

    assert report["summary"]["l0_gate"] == gate
    assert report["exit_code"] == exit_code
    assert f"**L0 GATE**: {gate}" in report["markdown"]
    assert any(check["status"] == "PASS" for check in report["results"])
    if checker_available:
        [ruff] = [check for check in report["results"] if check["check"] == "ruff_check"]
        assert ruff["status"] == gate
    else:
        assert report["error"] == "Could not complete check_ruff."


@pytest.mark.parametrize(
    ("ref", "diagnostic"),
    [
        ("HEAD", "No Python files"),
        ("missing-commit", "could not be read"),
        ("", "Invalid Git revision"),
        ("--no-index", "Invalid Git revision"),
        ("HEAD:agents/dev_agent", "Invalid Git revision"),
    ],
)
@pytest.mark.asyncio
async def test_real_empty_and_invalid_diffs_cannot_pass(runner, checkout, ref, diagnostic):
    report = await runner.run_json("dev-agent", level="l0", diff_ref=ref)

    assert report["summary"]["l0_gate"] == "ERROR"
    assert report["exit_code"] == 2
    assert diagnostic in report["error"]
    assert diagnostic in report["markdown"]


@pytest.mark.parametrize("kind", ["missing", "empty", "empty-python", "symlink", "structural-only"])
@pytest.mark.asyncio
async def test_real_unchecked_targets_cannot_pass(runner, checkout, kind):
    target = checkout / "agents/dev_agent"
    if kind == "missing":
        shutil.rmtree(target)
    elif kind == "empty":
        (target / "app.py").unlink()
        (target / "tests/__init__.py").unlink()
    elif kind == "empty-python":
        (target / "app.py").write_text("")
    elif kind == "symlink":
        (target / "app.py").unlink()
        (target / "app.py").symlink_to(checkout / "shared/other.py")
    else:
        config_file = checkout / ".acceptance/config.yaml"
        config = yaml.safe_load(config_file.read_text())
        for group in config["l0_gate"].values():
            for check, settings in group.items():
                settings["enabled"] = check == "test_exists"
        config_file.write_text(yaml.safe_dump(config))

    report = await runner.run_json("dev-agent", level="l0")
    assert report["summary"]["l0_gate"] == "ERROR"
    assert report["exit_code"] == 2
    assert "**L0 GATE**: ERROR" in report["markdown"]


@pytest.mark.parametrize("level", ["l1", "l2"])
@pytest.mark.asyncio
async def test_real_advisory_runs_cannot_pass_l0(runner, checkout, level):
    config_file = checkout / ".acceptance/config.yaml"
    config = yaml.safe_load(config_file.read_text())
    config["l1_check"]["spec_drift"]["enabled"] = False
    config_file.write_text(yaml.safe_dump(config))

    report = await runner.run_json("dev_agent", level=level)
    assert report["summary"]["l0_gate"] == "ERROR"
    assert report["exit_code"] == 0
    assert "L0 was not requested" in report["markdown"]
