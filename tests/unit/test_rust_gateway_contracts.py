"""Static contracts for the Rust gateway migration boundary."""

import re
import shlex
import tomllib
from pathlib import Path

import pytest
import yaml


@pytest.fixture
def ci_workflow() -> dict:
    workflow = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert isinstance(workflow, dict)
    return workflow


def test_rust_gateway_owns_public_gateway_routes() -> None:
    """The Rust gateway is the only public gateway implementation."""
    rust_routes = Path("rust/gateway/src/routes.rs").read_text(encoding="utf-8")
    compose = Path("docker/compose/docker-compose.app.yml").read_text(encoding="utf-8")

    assert not Path("gateway").exists()
    assert '.route("/health", get(health))' in rust_routes
    assert '.route("/ready", get(ready))' in rust_routes
    assert '.route("/api/feishu/webhook", post(feishu_webhook))' in rust_routes
    assert (
        '.route("/api/wecom/webhook", get(wecom_verify).post(wecom_webhook))'
        in rust_routes
    )
    assert "traefik.http.routers.gateway.rule=PathPrefix(`/webhook`)" in compose
    assert '.route("/webhook/feishu", post(feishu_webhook))' in rust_routes
    assert (
        '.route("/webhook/wecom", get(wecom_verify).post(wecom_webhook))'
        in rust_routes
    )


def test_github_actions_runs_rust_gateway_cutover_checks() -> None:
    """Public CI must guard the Rust gateway as a first-class backend runtime."""
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")

    assert "Go gateway tests" not in workflow
    assert "actions/setup-go" not in workflow
    assert "go test ./..." not in workflow
    assert "rust-gateway:" in workflow
    assert "cargo fmt --manifest-path rust/Cargo.toml --check" in workflow
    assert "cargo test --manifest-path rust/Cargo.toml --locked" in workflow
    assert (
        "cargo clippy --manifest-path rust/Cargo.toml --all-targets --locked -- -D warnings"
        in workflow
    )
    assert "cargo build --manifest-path rust/Cargo.toml --locked -p wisdoverse-cell-rust-gateway" in workflow
    assert "docker build -f rust/gateway/Dockerfile -t wisdoverse/cell-rust-gateway:ci ." in workflow


def test_rust_gateway_toolchain_matches_repository_pin(ci_workflow: dict) -> None:
    toolchain = tomllib.loads(Path("rust-toolchain.toml").read_text(encoding="utf-8"))["toolchain"]
    channel = toolchain["channel"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", channel), "Pin the full Rust release version"
    assert {"clippy", "rustfmt"} <= set(toolchain["components"])

    job = ci_workflow["jobs"]["rust-gateway"]
    for scope in (ci_workflow, job, *job["steps"]):
        assert "RUSTUP_TOOLCHAIN" not in scope.get("env", {})
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    installs = [line.strip() for line in commands.splitlines() if line.strip().startswith("rustup ")]
    assert installs == ["rustup install --no-self-update"]
    assert not re.search(r"\bRUSTUP_TOOLCHAIN\s*=|^[ \t]*cargo[ \t]+\+", commands, re.MULTILINE)

    dockerfile = Path("rust/gateway/Dockerfile").read_text(encoding="utf-8")
    builder = re.search(r"(?im)^FROM\s+rust:([\d.]+)(?:[-@]\S+)?\s+AS\s+builder$", dockerfile)
    assert builder and builder[1] == channel


def test_rust_gateway_consumers_use_cargo_package_name(ci_workflow: dict) -> None:
    gateway = Path("rust/gateway")
    package = tomllib.loads((gateway / "Cargo.toml").read_text(encoding="utf-8"))["package"]["name"]
    crate = package.replace("-", "_")
    main = (gateway / "src/main.rs").read_text(encoding="utf-8")
    imports = re.findall(r"^[ \t]*use\s+(?:::)?([\w-]+)\s*::", main, re.MULTILINE)
    assert {name for name in imports if name.replace("-", "_") == crate} == {crate}

    log_privacy = (gateway / "tests/log_privacy.rs").read_text(encoding="utf-8")
    assert f'env!("CARGO_BIN_EXE_{package}")' in log_privacy

    dockerfile = (gateway / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
    assert f"/target/release/{package} " in dockerfile
    makefile = Path("Makefile").read_text(encoding="utf-8").replace("\\\n", " ")
    commands = "\n".join(step.get("run", "") for step in ci_workflow["jobs"]["rust-gateway"]["steps"])
    for source, prefix in (
        (commands, "cargo build"),
        (dockerfile, "RUN cargo build"),
        (makefile, "cargo build"),
        (makefile, "cargo run"),
    ):
        command, = (line for line in source.splitlines() if line.strip().startswith(prefix + " "))
        args = shlex.split(command, comments=True)
        assert args[args.index("-p") + 1] == package, command
