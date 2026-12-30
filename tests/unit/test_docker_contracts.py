"""Static checks for Docker runtime dependency contracts."""

import ast
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from runpy import run_path

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

RUNTIME_REQUIREMENTS = {
    Path("agents/requirement_manager"): Path("agents/requirement_manager/requirements.txt"),
    Path("agents/chat_agent"): Path("agents/chat_agent/requirements.txt"),
    Path("agents/pjm_agent"): Path("agents/pjm_agent/requirements.txt"),
    Path("agents/dev_agent"): Path("agents/dev_agent/requirements.txt"),
    Path("services/gateways/user_interaction"): Path(
        "services/gateways/user_interaction/requirements.txt"
    ),
    Path("shared/capabilities/analysis"): Path("shared/capabilities/analysis/requirements.txt"),
    Path("shared/capabilities/evolution"): Path("shared/capabilities/evolution/requirements.txt"),
}

PYTHON_RUNTIME_ROLES = {
    "ai-core": "agents.requirement_manager.app.main:app",
    "sync-module": "shared.capabilities.sync.app.main:app",
    "analysis-module": "shared.capabilities.analysis.app.main:app",
    "pjm-agent": "agents.pjm_agent.app.main:app",
    "chat-agent": "agents.chat_agent.app.main:app",
    "qa-agent": "agents.qa_agent.app.main:app",
    "dev-agent": "agents.dev_agent.app.main:app",
    "evolution-module": "shared.capabilities.evolution.app.main:app",
}

PYTHON_COMPATIBILITY_ROLES = {
    "user-interaction-gateway": "services.gateways.user_interaction.app.main:app",
}

RUNTIME_DB_USERS = {
    "chat_agent",
    "pjm_agent",
    "sync_agent",
    "analysis_agent",
    "qa_agent",
    "dev_agent",
    "evolution_agent",
}


def _imports_llm_gateway(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "shared.infra.llm_gateway":
            return True
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "shared.infra.llm_gateway":
                    return True
    return False


def _compose_service_block(compose: str, service: str) -> str:
    lines = compose.splitlines()
    start = next(i for i, line in enumerate(lines) if line == f"  {service}:")
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("  ") and not lines[i].startswith("    "):
            end = i
            break
    return "\n".join(lines[start:end])


def test_unified_runtime_litellm_pins_are_consistent() -> None:
    paths = [Path("requirements.txt"), Path("requirements-lock.txt"), *RUNTIME_REQUIREMENTS.values()]
    pins = {
        next(line for line in path.read_text().splitlines() if line.startswith("litellm=="))
        for path in paths
    }
    assert len(pins) == 1, f"Unified runtime has conflicting LiteLLM pins: {pins}"


def _async_database_specs(path: Path) -> dict[str, SpecifierSet]:
    names = {"sqlalchemy", "asyncpg"}
    specs = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        declaration = line.partition("#")[0].strip()
        match = re.match(r"[a-zA-Z0-9_.-]+", declaration)
        if match is None or match[0].lower() not in names:
            continue

        name = match[0].lower()
        requirement = Requirement(declaration)
        assert name not in specs, f"{path} declares {name} more than once"
        assert requirement.marker is None and requirement.specifier, (
            f"{path} must declare version bounds for {name} without a marker"
        )
        if name == "sqlalchemy":
            assert "asyncio" in {extra.lower() for extra in requirement.extras}, (
                f"{path} must declare the SQLAlchemy asyncio extra"
            )
        specs[name] = requirement.specifier

    missing = names - specs.keys()
    assert not missing, f"{path} is missing {sorted(missing)}"
    return specs


def test_pr_393_async_database_requirements_match_lock() -> None:
    lock = Path("requirements-lock.txt")
    expected = _async_database_specs(lock)
    for path in (
        "requirements.txt",
        "docker/requirements/agent-base.txt",
        "agents/chat_agent/requirements.txt",
        "agents/dev_agent/requirements.txt",
        "agents/pjm_agent/requirements.txt",
        "agents/qa_agent/requirements.txt",
        "services/gateways/user_interaction/requirements.txt",
        "shared/capabilities/analysis/requirements.txt",
        "shared/capabilities/sync/requirements.txt",
    ):
        assert _async_database_specs(Path(path)) == expected, (
            f"{path} must match the async database version bounds in {lock}"
        )


def test_docker_runtime_units_that_use_llm_gateway_install_litellm() -> None:
    """Per-package requirements files must include LiteLLM when their runtime uses LLMGateway."""
    for root, requirements_path in RUNTIME_REQUIREMENTS.items():
        uses_llm_gateway = any(
            _imports_llm_gateway(path)
            for path in root.rglob("*.py")
            if "tests" not in path.parts and "__pycache__" not in path.parts
        )
        if not uses_llm_gateway:
            continue

        requirements = requirements_path.read_text(encoding="utf-8")
        assert "litellm" in requirements.lower(), (
            f"{root} imports shared.infra.llm_gateway but {requirements_path} "
            "does not install litellm for the unified Docker runtime image"
        )


def test_qa_runtime_installs_ruff_for_acceptance_checks() -> None:
    requirement = next(
        line for line in Path("requirements.txt").read_text().splitlines()
        if line.startswith("ruff")
    )
    dockerfile = Path("docker/Dockerfile.agents").read_text()
    assert "COPY agents/qa_agent/requirements.txt /build/requirements-qa.txt" in dockerfile
    assert "-r /build/requirements-qa.txt" in dockerfile
    assert "pyproject.toml /app/pyproject.toml" in dockerfile
    assert requirement in Path("agents/qa_agent/requirements.txt").read_text().splitlines()


def test_unified_agents_image_dispatches_every_role() -> None:
    """The platform Dockerfile + entrypoint must reach every agent and capability."""
    dockerfile = Path("docker/Dockerfile.agents").read_text(encoding="utf-8")
    entrypoint = Path("docker/agents-entrypoint.sh").read_text(encoding="utf-8")

    # Single platform image: one runtime stage, no per-role builder/runtime stages.
    assert "AS runtime" in dockerfile
    assert "AS builder" in dockerfile
    assert 'pip install -i "$PIP_INDEX_URL"' not in dockerfile
    assert 'if [ -n "$PIP_INDEX_URL" ]' in dockerfile
    assert "FROM builder-base AS evolution-builder" not in dockerfile
    assert "FROM runtime-base AS evolution-module" not in dockerfile

    # Every role appears in the dispatcher and points at the right ASGI app.
    assert "cell-supervisor.py" in dockerfile
    assert "cell)" in entrypoint
    assert "wisdoverse-cell-supervisor" in entrypoint
    supervisor = Path("docker/cell-supervisor.py").read_text(encoding="utf-8")
    assert "bootstrap_control_plane_tables()" in supervisor
    assert "CELL_BOOTSTRAP_CONTROL_PLANE" in supervisor
    assert '"--no-control-socket"' in supervisor
    for role, app_path in (PYTHON_RUNTIME_ROLES | PYTHON_COMPATIBILITY_ROLES).items():
        assert role in entrypoint, f"entrypoint missing dispatch case for {role}"
        assert app_path in entrypoint, (
            f"entrypoint dispatcher does not bind {role} to {app_path}"
        )


@pytest.fixture
def docker_smoke_services() -> dict:
    compose = yaml.safe_load(Path("docker-compose.test.yml").read_text(encoding="utf-8"))
    assert isinstance(compose, dict)
    services = compose["services"]
    assert isinstance(services, dict)
    return services


def test_docker_smoke_uses_final_agents_stage(docker_smoke_services: dict) -> None:
    build = docker_smoke_services["ai-core"]["build"]
    dockerfile = Path(build["context"], build["dockerfile"]).read_text(encoding="utf-8")
    stages = [
        line.split()
        for line in dockerfile.splitlines()
        if line.lstrip().upper().startswith("FROM ")
    ]
    final_stage = stages[-1]
    final_alias = final_stage[-1] if final_stage[-2].upper() == "AS" else None
    assert build.get("target") in {None, "", final_alias}


@pytest.fixture
def launcher_path(tmp_path: Path) -> Path:
    entrypoint = Path("docker/agents-entrypoint.sh").resolve()
    (tmp_path / "wisdoverse-agent").symlink_to(entrypoint)
    (tmp_path / "sh").symlink_to("/bin/sh")
    for name, script in {
        "alembic": "exit 0",
        "gunicorn": 'printf "%s\\n" "${0##*/}" "$@"',
        "python": 'printf "%s\\n" "${0##*/}" "$@"',
    }.items():
        executable = tmp_path / name
        executable.write_text(f"#!/bin/sh\n{script}\n")
        executable.chmod(0o755)
    return tmp_path


def _gunicorn_args(app: str, port: int) -> list[str]:
    return [
        "gunicorn",
        app,
        "--worker-class",
        "uvicorn.workers.UvicornWorker",
        "--workers",
        "1",
        "--bind",
        f"0.0.0.0:{port}",
        "--timeout",
        "120",
        "--graceful-timeout",
        "30",
        "--keep-alive",
        "5",
        "--access-logfile",
        "-",
        "--access-logformat",
        '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s %(D)s',
    ]


def test_docker_smoke_launches_requirements(
    docker_smoke_services: dict, launcher_path: Path
) -> None:
    service = docker_smoke_services["ai-core"]
    command = service["command"]
    args = shlex.split(command) if isinstance(command, str) else command
    environment = {name: str(value) for name, value in service["environment"].items()}
    result = subprocess.run(
        [launcher_path / "wisdoverse-agent", *args],
        env={**environment, "PATH": str(launcher_path)},
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == _gunicorn_args(PYTHON_RUNTIME_ROLES["ai-core"], 8000)


@pytest.mark.parametrize(
    ("role", "port"),
    [
        ("ai-core", 8000),
        ("requirement-manager", 8000),
        ("sync-module", 8010),
        ("analysis-module", 8011),
        ("pjm-agent", 8012),
        ("chat-agent", 8013),
        ("qa-agent", 8014),
        ("dev-agent", 8015),
        ("evolution-module", 8016),
        ("user-interaction-gateway", 8013),
        ("cell", None),
    ],
)
@pytest.mark.parametrize("selection", ["positional", "empty-env", "env", "conflict"])
def test_launcher_dispatches_selected_role(
    launcher_path: Path, role: str, port: int | None, selection: str
) -> None:
    flags = ["--name", "runtime contract"]
    environment = {"PATH": str(launcher_path)}
    other_role = "sync-module" if role == "ai-core" else "ai-core"
    role_args = {
        "positional": [role],
        "empty-env": [role],
        "env": [],
        "conflict": [other_role],
    }[selection]
    if selection == "empty-env":
        environment["WISDOVERSE_AGENT"] = ""
    if selection in {"env", "conflict"}:
        environment["WISDOVERSE_AGENT"] = role

    result = subprocess.run(
        [launcher_path / "wisdoverse-agent", *role_args, *flags],
        env=environment,
        capture_output=True,
        text=True,
        timeout=5,
    )

    if port is None:
        expected = ["python", "/usr/local/bin/wisdoverse-cell-supervisor"]
    else:
        app_role = "ai-core" if role == "requirement-manager" else role
        apps = PYTHON_RUNTIME_ROLES | PYTHON_COMPATIBILITY_ROLES
        expected = _gunicorn_args(apps[app_role], port)
    if selection == "conflict":
        expected.append(other_role)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [*expected, *flags]


def test_docker_smoke_requires_integration_services(docker_smoke_services: dict) -> None:
    environment = docker_smoke_services["test-runner"]["environment"]
    if isinstance(environment, list):
        environment = dict(item.split("=", 1) for item in environment if "=" in item)
    assert any(
        str(environment.get(mode)) == "1" for mode in ("INTEGRATION_TEST", "DOCKER_INTEGRATION")
    ), "The Docker test runner must enable integration mode"


@pytest.mark.parametrize("project_name", [None, "explicit-cell"])
@pytest.mark.parametrize("runner_status", [0, 7, 23])
def test_docker_smoke_make_propagates_runner_failure(
    tmp_path: Path, project_name: str | None, runner_status: int
) -> None:
    make = shutil.which("make")
    assert make
    docker = tmp_path / "docker"
    calls = tmp_path / "docker-calls"
    docker.write_text(
        "#!/bin/sh\n"
        'printf "CALL\\n" >> "$DOCKER_CALLS"\n'
        'printf "%s\\n" "$@" >> "$DOCKER_CALLS"\n'
        'exit "$RUNNER_STATUS"\n'
    )
    docker.chmod(0o755)

    environment = {
        "PATH": str(tmp_path),
        "LC_ALL": "C",
        "DOCKER_CALLS": str(calls),
        "RUNNER_STATUS": str(runner_status),
    }
    if project_name is not None:
        environment["COMPOSE_PROJECT_NAME"] = project_name

    result = subprocess.run(
        [make, "docker-test"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=5,
    )

    expected_project = f"{project_name or 'wisdoverse-cell'}-smoke"
    assert calls.read_text().splitlines() == [
        "CALL",
        "compose",
        "-p",
        expected_project,
        "-f",
        "docker-compose.test.yml",
        "up",
        "--build",
        "--exit-code-from",
        "test-runner",
    ]
    assert result.returncode == (0 if runner_status == 0 else 2), result.stdout + result.stderr
    if runner_status:
        assert f"Error {runner_status}" in result.stderr, result.stdout + result.stderr


def test_default_compose_exposes_cell_runtime_instead_of_split_agents() -> None:
    """The default root Compose file must present Cell as the Docker runtime boundary."""
    compose = Path("docker-compose.yml").read_text(encoding="utf-8")

    cell = _compose_service_block(compose, "cell")
    assert "wisdoverse/cell-agents:" in cell
    assert 'command: ["cell"]' in cell
    assert "ports:" not in cell
    for internal_port in ("8000", "50051", "8010", "8011", "8012", "8013", "8014", "8015", "8016"):
        assert f'- "{internal_port}"' in cell

    gateway = _compose_service_block(compose, "gateway")
    assert "ports:" not in gateway
    assert 'expose:\n      - "8080"' in gateway
    assert "GATEWAY_GRPC_AI_SERVICE_ADDR: cell:50051" in gateway
    assert "GATEWAY_FEISHU_CHAT_AGENT_ADDR: cell:8013" in gateway
    assert "GATEWAY_FEISHU_PM_AGENT_ADDR: cell:8012" in gateway
    assert "cell:" in gateway

    for role in PYTHON_RUNTIME_ROLES:
        block = _compose_service_block(compose, role)
        assert 'profiles: ["split-agents"]' in block, (
            f"{role} must not start in the default Cell compose topology"
        )
        assert "ports:" not in block, f"{role} must not publish host ports"


@pytest.mark.parametrize(
    ("compose_path", "upstream", "owners"),
    [
        ("docker-compose.yml", "cell", ("cell", "ai-core")),
        ("docker/compose/docker-compose.app.yml", "ai-core", ("ai-core",)),
    ],
)
def test_operator_proxy_compose_contract(
    compose_path: str, upstream: str, owners: tuple[str, ...]
) -> None:
    compose = Path(compose_path).read_text(encoding="utf-8")
    web = _compose_service_block(compose, "web")
    router = "traefik.http.routers.web-auth"
    assert (
        f'{router}.rule=PathPrefix(`/api/auth`) || Path(`/api/operator/control-plane`) || '
        'PathPrefix(`/api/operator/control-plane/`) || PathPrefix(`/api/operator/requirements/`)"'
    ) in web
    assert f"{router}.entrypoints=web" in web
    assert f"{router}.priority=300" in web
    assert f"{router}.service=web" in web
    assert (
        f"CONTROL_PLANE_API_BASE_URL: ${{CONTROL_PLANE_API_BASE_URL:-http://{upstream}:8000/api/v1}}"
        in web
    )
    assert "NEXTAUTH_URL: ${NEXTAUTH_URL:-http://localhost:${HTTP_PORT:-80}}" in web
    assert "CONTROL_PLANE_OPERATOR_TOKEN: ${CONTROL_PLANE_OPERATOR_TOKEN:-}" in web
    assert "CONTROL_PLANE_INTERNAL_KEY: ${CONTROL_PLANE_INTERNAL_KEY:-${INTERNAL_SERVICE_KEY:-}}" in web
    assert "PM_API_KEY: ${PM_API_KEY:-}" in web
    assert compose.count("CONTROL_PLANE_OPERATOR_TOKEN: ") == 1
    assert compose.count("CONTROL_PLANE_INTERNAL_KEY: ") == 1

    grant_env = "CONTROL_PLANE_OPERATORS_JSON: "
    assert compose.count(grant_env) == len(owners)
    for owner in owners:
        assert f"{grant_env}${{CONTROL_PLANE_OPERATORS_JSON:-}}" in _compose_service_block(compose, owner)


def test_example_leaves_operator_settings_empty() -> None:
    env_example = Path(".env.example").read_text(encoding="utf-8").splitlines()
    for name in (
        "CONTROL_PLANE_API_BASE_URL",
        "CONTROL_PLANE_BASE_URL",
        "CONTROL_PLANE_OPERATOR_TOKEN",
        "CONTROL_PLANE_INTERNAL_KEY",
        "CONTROL_PLANE_OPERATORS_JSON",
        "NEXTAUTH_URL",
    ):
        assert f"{name}=" in env_example


def test_control_plane_worker_overlay_matches_bundled_and_split_topologies() -> None:
    worker = Path("docker/compose/docker-compose.control-plane-worker.yml").read_text(
        encoding="utf-8"
    )
    service = _compose_service_block(worker, "control-plane-worker")
    assert 'profiles: ["control-plane-worker"]' in service
    assert "container_name:" not in service
    assert (
        "CONTROL_PLANE_BASE_URL: "
        "${CONTROL_PLANE_BASE_URL:-http://cell:8000}"
    ) in service
    assert (
        "CONTROL_PLANE_WORKER_INTERNAL_KEY: ${CONTROL_PLANE_WORKER_INTERNAL_KEY:-"
        "${INTERNAL_SERVICE_KEY:-}}"
    ) in service
    assert (
        "CONTROL_PLANE_WORKER_OPERATOR_TOKEN: "
        "${CONTROL_PLANE_WORKER_OPERATOR_TOKEN:-}"
    ) in service
    assert 'external: true' in worker
    assert "name: ${COMPOSE_PROJECT_NAME:-wisdoverse-cell}_backend" in worker

    compose = Path("docker-compose.yml").read_text(encoding="utf-8")
    app_security = compose.split("x-app-security-env: &app-security-env", 1)[1].split(
        "x-healthcheck-defaults:", 1
    )[0]
    assert "INTERNAL_SERVICE_KEY: ${INTERNAL_SERVICE_KEY:-}" in app_security
    for service_name in ("cell", "ai-core"):
        block = _compose_service_block(compose, service_name)
        assert "[*llm-env, *app-security-env]" in block
        assert "CONTROL_PLANE_OPERATORS_JSON: ${CONTROL_PLANE_OPERATORS_JSON:-}" in block


def test_bundled_operator_grant_only_reaches_ai_core(monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor = run_path("docker/cell-supervisor.py")
    operator_grants = "synthetic-server-grants"
    monkeypatch.setenv("CONTROL_PLANE_OPERATORS_JSON", operator_grants)
    for service in supervisor["SERVICES"]:
        env = supervisor["service_env"](service)
        if service["name"] == "ai-core":
            assert env["CONTROL_PLANE_OPERATORS_JSON"] == operator_grants
        else:
            assert "CONTROL_PLANE_OPERATORS_JSON" not in env


def test_development_override_only_publishes_infrastructure_ports() -> None:
    """Local Docker can expose infra for tools without exposing agent/module ports."""
    override = Path("docker-compose.override.yml").read_text(encoding="utf-8")

    for service in ("postgres", "redis", "milvus"):
        block = _compose_service_block(override, service)
        assert "ports:" in block, f"{service} should be reachable from local tools"

    assert "${POSTGRES_HOST_PORT:-15432}:5432" in override
    assert "${REDIS_HOST_PORT:-16379}:6379" in override

    for service in ("cell", "gateway"):
        block = _compose_service_block(override, service)
        assert "ports:" not in block, f"{service} should stay behind Traefik"

    assert "backend:\n    internal: false" in override

    root_compose = Path("docker-compose.yml").read_text(encoding="utf-8")
    root_backend = root_compose.split("  backend:", 1)[1].split("  frontend:", 1)[0]
    assert "driver: bridge" in root_backend
    assert "internal: true" in root_backend
    milvus = _compose_service_block(root_compose, "milvus")
    assert "DEPLOY_MODE: STANDALONE" in milvus
    assert 'ETCD_USE_EMBED: "true"' in milvus


def test_compose_topologies_share_unified_agents_image() -> None:
    """Every Python service in every Compose topology must share the platform image and dispatch its role."""
    compose_path = Path("docker/compose/docker-compose.app.yml")
    compose = compose_path.read_text(encoding="utf-8")
    for role in PYTHON_RUNTIME_ROLES:
        assert f"  {role}:" in compose, f"{compose_path} is missing {role}"
        block = _compose_service_block(compose, role)
        assert (
            "wisdoverse/cell-agents:" in block
        ), f"{compose_path} does not point {role} at the unified platform image"
        assert (
            f'- {role}' in block or f'"{role}"' in block
        ), f"{compose_path} does not dispatch {role} via command"


def test_rust_gateway_is_default_and_only_gateway_runtime() -> None:
    """The canonical gateway runtime must be Rust with no Go rollback overlay."""
    app = Path("docker/compose/docker-compose.app.yml").read_text(encoding="utf-8")
    root_compose = Path("docker-compose.yml").read_text(encoding="utf-8")
    prod_shadow = Path(
        "docker/compose/docker-compose.rust-gateway-prod-shadow.yml"
    ).read_text(encoding="utf-8")
    shadow = Path("docker/compose/docker-compose.rust-gateway-shadow.yml").read_text(
        encoding="utf-8"
    )
    env_example = Path(".env.example").read_text(encoding="utf-8")

    app_gateway = _compose_service_block(app, "gateway")
    assert "dockerfile: rust/gateway/Dockerfile" in app_gateway
    assert "image: ${REGISTRY:-}wisdoverse/cell-rust-gateway:${VERSION:-latest}" in app_gateway
    assert "GATEWAY_IMPLEMENTATION: rust" in app_gateway
    assert "image: ${REGISTRY:-}wisdoverse/cell-gateway:${VERSION:-latest}" not in app_gateway
    assert "context: ../../gateway" not in app_gateway

    root_gateway = _compose_service_block(root_compose, "gateway")
    assert "dockerfile: rust/gateway/Dockerfile" in root_gateway
    assert "image: ${REGISTRY:-}wisdoverse/cell-rust-gateway:${VERSION:-latest}" in root_gateway
    assert "GATEWAY_IMPLEMENTATION: rust" in root_gateway

    prod_compose = Path("docker/compose/docker-compose.prod.yml").read_text(
        encoding="utf-8"
    )
    prod_gateway = _compose_service_block(prod_compose, "gateway")
    assert "image: ${REGISTRY}wisdoverse/cell-rust-gateway:${VERSION}" in prod_gateway
    assert "build: !reset null" in prod_gateway
    assert "GATEWAY_IMPLEMENTATION: rust" in prod_gateway

    root_prod = Path("docker-compose.prod.yml").read_text(encoding="utf-8")
    root_prod_gateway = _compose_service_block(root_prod, "gateway")
    assert "image: ${REGISTRY}wisdoverse/cell-rust-gateway:${VERSION}" in root_prod_gateway
    assert "build: !reset null" in root_prod_gateway
    assert "GATEWAY_IMPLEMENTATION: rust" in root_prod_gateway

    assert not Path("gateway").exists()
    assert not Path("docker/compose/docker-compose.go-gateway-legacy.yml").exists()
    assert not Path("docker/compose/docker-compose.go-gateway-legacy-prod.yml").exists()

    makefile = Path("Makefile").read_text(encoding="utf-8")
    assert "COMPOSE_RUST_GATEWAY_PROD" in makefile
    assert "COMPOSE_RUST_GATEWAY_PROD_SHADOW" in makefile
    assert "COMPOSE_GO_GATEWAY_LEGACY" not in makefile
    assert "COMPOSE_GO_GATEWAY_LEGACY_PROD" not in makefile
    assert "RUST_GATEWAY_LOCAL_EVIDENCE_REPORT ?=" in makefile
    assert "rust-gateway-prod-gate:" in makefile
    assert "rust-gateway-local-shadow-gate:" in makefile
    assert "RUST_GATEWAY_PROD_ALLOW_LOCAL_URLS=true" in makefile
    assert "rust-gateway-prod-shadow-check:" in makefile
    assert "rust-gateway-prod-shadow-config:" in makefile
    assert "rust-gateway-prod-cutover-config:" in makefile
    assert "rust_gateway_prod_shadow_preflight.py" in makefile
    assert "RUST_GATEWAY_PROD_EVIDENCE_REPORT ?=" in makefile
    assert "up-prod-rust-gateway-shadow: rust-gateway-prod-shadow-config" in makefile
    assert (
        "up-prod-rust-gateway: rust-gateway-prod-cutover-config rust-gateway-prod-gate"
        in makefile
    )
    assert "up-dev-go-gateway-legacy:" not in makefile
    assert "up-prod-go-gateway-legacy:" not in makefile
    assert "$(COMPOSE_GO_GATEWAY_LEGACY_PROD)" not in makefile

    prod_shadow_runtime = _compose_service_block(prod_shadow, "rust-gateway-shadow")
    assert "image: ${REGISTRY}wisdoverse/cell-rust-gateway:${VERSION}" in prod_shadow_runtime
    assert "build: !reset null" in prod_shadow_runtime
    assert "GATEWAY_IMPLEMENTATION: rust-shadow" in prod_shadow_runtime
    assert "RUST_GATEWAY_SHADOW_HOST is required" in prod_shadow_runtime
    assert "traefik.http.routers.rust-gateway-shadow.rule" in prod_shadow_runtime
    assert "traefik.http.routers.rust-gateway-shadow.entrypoints=websecure" in prod_shadow_runtime
    assert "traefik.http.routers.rust-gateway-shadow.tls=true" in prod_shadow_runtime
    assert (
        "traefik.http.routers.rust-gateway-shadow.tls.certresolver=letsencrypt"
        in prod_shadow_runtime
    )
    assert "ports:" not in prod_shadow_runtime

    shadow_gateway = _compose_service_block(shadow, "gateway")
    assert "${GATEWAY_PORT:-8080}:8080" in shadow_gateway
    assert "replicas: 1" in shadow_gateway
    assert "image:" not in shadow_gateway
    assert "GATEWAY_IMPLEMENTATION:" not in shadow_gateway

    shadow_runtime = _compose_service_block(shadow, "rust-gateway-shadow")
    assert "image: ${REGISTRY:-}wisdoverse/cell-rust-gateway:${VERSION:-latest}" in shadow_runtime
    assert "GATEWAY_IMPLEMENTATION: rust-shadow" in shadow_runtime
    assert "${RUST_GATEWAY_SHADOW_PORT:-18080}:8080" in shadow_runtime

    for gateway in (app_gateway, root_gateway, prod_shadow_runtime, shadow_runtime):
        assert "PM_API_KEY: ${PM_API_KEY:-}" in gateway
        assert "GATEWAY_FEISHU_INTERNAL_SERVICE_KEY: ${INTERNAL_SERVICE_KEY:-}" in gateway

    assert "external: false" in shadow
    assert "RUST_GATEWAY_SHADOW_PORT=18080" in env_example
    assert "RUST_GATEWAY_LOCAL_EVIDENCE_REPORT=" in env_example
    assert "GATEWAY_HOST=" in env_example
    assert "HTTPS_PORT=443" in env_example
    assert "TRAEFIK_ACME_EMAIL=" in env_example

    proxy_compose = Path("docker/compose/docker-compose.proxy.yml").read_text(
        encoding="utf-8"
    )
    assert "image: traefik:v3.6" in proxy_compose
    prod_gateway = _compose_service_block(prod_compose, "gateway")
    assert "GATEWAY_HOST is required" in prod_gateway
    assert "traefik.http.routers.gateway.rule=Host(`${GATEWAY_HOST:?" in prod_gateway
    assert "PathPrefix(`/`)" in prod_gateway
    assert "traefik.http.routers.gateway.entrypoints=websecure" in prod_gateway
    assert "traefik.http.routers.gateway.tls=true" in prod_gateway
    assert "traefik.http.routers.gateway.tls.certresolver=letsencrypt" in prod_gateway
    prod_traefik_service = _compose_service_block(prod_compose, "traefik")
    assert "--entrypoints.websecure.address=:443" in prod_traefik_service
    assert "--providers.file.directory=/etc/traefik/dynamic" in prod_traefik_service
    assert "--certificatesresolvers.letsencrypt.acme.email=${TRAEFIK_ACME_EMAIL:?" in prod_traefik_service
    assert "--certificatesresolvers.letsencrypt.acme.storage=/letsencrypt/acme.json" in prod_traefik_service
    assert (
        "--certificatesresolvers.letsencrypt.acme.httpchallenge.entrypoint=web"
        in prod_traefik_service
    )
    assert "TRAEFIK_ACME_EMAIL is required" in prod_traefik_service
    assert "${HTTPS_PORT:-443}:443" in prod_compose
    assert "traefik_letsencrypt:/letsencrypt" in prod_compose
    assert "/etc/traefik/traefik.yml" not in prod_traefik_service


def test_production_overrides_share_unified_agents_image() -> None:
    """Production Compose overlays must point every Python service at the unified image and disable local builds."""
    root_prod = Path("docker-compose.prod.yml").read_text(encoding="utf-8")
    root_cell = _compose_service_block(root_prod, "cell")
    assert "image: ${REGISTRY}wisdoverse/cell-agents:${VERSION}" in root_cell
    assert 'command: ["cell"]' in root_cell
    assert "build: !reset null" in root_cell

    compose_path = Path("docker/compose/docker-compose.prod.yml")
    compose = compose_path.read_text(encoding="utf-8")
    for role in PYTHON_RUNTIME_ROLES:
        assert f"  {role}:" in compose, f"{compose_path} is missing {role}"
        assert (
            "image: ${REGISTRY}wisdoverse/cell-agents:${VERSION}" in compose
        ), f"{compose_path} does not pin the unified agents image"
        block = _compose_service_block(compose, role)
        assert "build: !reset null" in block, (
            f"{compose_path} must disable local build for {role} in production"
        )


def test_docker_init_script_creates_compose_runtime_db_users() -> None:
    """Clean Docker databases must contain every per-runtime DB user used by Compose."""
    init_sh = Path("docker/init-scripts/02-agent-users.sh").read_text(encoding="utf-8")
    init_sql = Path("docker/init-scripts/02-agent-users.sql").read_text(encoding="utf-8")
    makefile = Path("Makefile").read_text(encoding="utf-8")

    assert "--host \"${POSTGRES_HOST}\"" in init_sh
    assert "current_database()" in init_sql
    assert "GRANT CONNECT ON DATABASE wisdoverse-cell" not in init_sql
    assert "GRANT USAGE, CREATE ON SCHEMA public" in init_sql
    assert "up: db-bootstrap" in makefile
    assert "up -d --wait postgres" in makefile
    assert "/docker-entrypoint-initdb.d/02-agent-users.sh" in makefile
    assert "/docker-entrypoint-initdb.d/02-agent-users.sql" in makefile

    for db_user in RUNTIME_DB_USERS:
        assert f'create_or_update_role "{db_user}"' in init_sh
        assert f"TO {db_user}" in init_sql


def test_runtime_apps_wire_db_manager_into_infra_health() -> None:
    """Runtime health checks must validate Postgres through the service DB manager."""
    app_paths = [
        Path("agents/chat_agent/app/main.py"),
        Path("agents/pjm_agent/app/main.py"),
        Path("agents/qa_agent/app/main.py"),
        Path("shared/capabilities/sync/app/main.py"),
        Path("shared/capabilities/analysis/app/main.py"),
    ]
    for app_path in app_paths:
        source = app_path.read_text(encoding="utf-8")
        assert "from ..db.database import db_manager" in source
        assert "InfraHealthPlugin(db_manager=db_manager" in source or (
            "InfraHealthPlugin(\n"
            in source
            and "db_manager=db_manager" in source
        )

    gateway_source = Path("services/gateways/user_interaction/app/main.py").read_text(
        encoding="utf-8"
    )
    assert "from ..db.database import db_manager" not in gateway_source
    assert "InfraHealthPlugin(db_manager=db_manager" not in gateway_source


def test_production_compose_requires_runtime_db_passwords() -> None:
    """Production overlays must not fall back to local-dev runtime DB passwords."""
    prod_files = [
        Path("docker-compose.prod.yml"),
        Path("docker/compose/docker-compose.prod.yml"),
    ]
    required_vars = {
        "CHAT_AGENT_DB_PASSWORD",
        "PM_AGENT_DB_PASSWORD",
        "SYNC_MODULE_DB_PASSWORD",
        "ANALYSIS_MODULE_DB_PASSWORD",
        "QA_AGENT_DB_PASSWORD",
        "DEV_AGENT_DB_PASSWORD",
        "EVOLUTION_MODULE_DB_PASSWORD",
    }
    for compose_path in prod_files:
        compose = compose_path.read_text(encoding="utf-8")
        for var_name in required_vars:
            assert f"${{{var_name}:?{var_name} is required}}" in compose


def test_split_python_runtimes_share_otel_endpoint_contract() -> None:
    """Every Python runtime needs an OTLP endpoint before service extraction."""
    compose = Path("docker/compose/docker-compose.app.yml").read_text(
        encoding="utf-8"
    )

    assert "x-otel-env: &otel-env" in compose
    assert "OTEL_EXPORTER_OTLP_ENDPOINT: ${OTEL_ENDPOINT:-http://tempo:4317}" in compose

    for service_name in PYTHON_RUNTIME_ROLES:
        block = _compose_service_block(compose, service_name)
        assert "*otel-env" in block, f"{service_name} does not merge the OTEL env"
        assert f"OTEL_SERVICE_NAME: {service_name}" in block


def test_prometheus_rules_cover_outbox_and_dlq_failure_modes() -> None:
    """P0-3 observability must alert on outbox lag and DLQ growth."""
    prometheus = Path("docker/prometheus/prometheus.yml").read_text(encoding="utf-8")
    observability_compose = Path(
        "docker/compose/docker-compose.observability.yml"
    ).read_text(encoding="utf-8")
    application_rules = Path("docker/prometheus/rules/application.yml").read_text(
        encoding="utf-8"
    )

    assert "- /etc/prometheus/rules/*.yml" in prometheus
    assert "../prometheus/rules:/etc/prometheus/rules:ro" in observability_compose

    required_alerts = {
        "OutboxBacklogAgeWarning": [
            '{__name__="wisdoverse-cell_outbox_pending_oldest_age_seconds"} > 300',
            "severity: warning",
            "outbox-dispatcher-stuck-or-lagging",
        ],
        "OutboxBacklogAgeCritical": [
            '{__name__="wisdoverse-cell_outbox_pending_oldest_age_seconds"} > 900',
            "severity: critical",
            "outbox-dispatcher-stuck-or-lagging",
        ],
        "EventBusDLQGrowth": [
            'increase({__name__="wisdoverse-cell_eventbus_dlq_messages_total"}[5m])',
            "severity: critical",
            "dlq-growth-on-dlqfailed",
        ],
        "EventBusDLQNotEmpty": [
            '{__name__="wisdoverse-cell_eventbus_dlq_length"} > 0',
            "severity: warning",
            "dlq-growth-on-dlqfailed",
        ],
    }
    for alert_name, snippets in required_alerts.items():
        block = _alert_rule_block(application_rules, alert_name)
        for snippet in snippets:
            assert snippet in block, f"{alert_name} missing {snippet}"


def test_prometheus_rules_escape_hyphenated_metric_names() -> None:
    """PromQL selectors for ``wisdoverse-cell_*`` metrics must be parseable."""
    application_rules = Path("docker/prometheus/rules/application.yml").read_text(
        encoding="utf-8"
    )

    assert '{__name__="wisdoverse-cell_' in application_rules
    forbidden_plain_selectors = [
        "expr: wisdoverse-cell_",
        "rate(wisdoverse-cell_",
        "increase(wisdoverse-cell_",
        "sum(wisdoverse-cell_",
    ]
    for selector in forbidden_plain_selectors:
        assert selector not in application_rules


def _alert_rule_block(rules: str, alert_name: str) -> str:
    marker = f"      - alert: {alert_name}"
    start = rules.index(marker)
    next_alert = rules.find("\n      - alert: ", start + len(marker))
    if next_alert == -1:
        return rules[start:]
    return rules[start:next_alert]
