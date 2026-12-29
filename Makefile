# Wisdoverse Cell - Makefile

.PHONY: all proto proto-python setup test test-public test-unit test-unit-full test-integration test-lean test-roadmap test-e2e test-python-full install dev openapi-snapshots migration-test typecheck python-dependency-audit split-deploy-dev split-deploy-qa split-deploy-pjm split-deploy-requirement

PYTEST ?= python -m pytest
DEV_MIGRATION_REHEARSAL_REPORT ?= .artifacts/s41-dev-postgresql.json
RUST_GATEWAY_LOCAL_EVIDENCE_REPORT ?= .artifacts/rust-gateway-local-shadow-check.json
RUST_GATEWAY_PROD_EVIDENCE_REPORT ?= .artifacts/rust-gateway-prod-shadow-check.json

PYTEST_PUBLIC_PATHS = \
	tests/unit/test_repository_instructions.py \
	tests/unit/test_historical_evidence.py \
	tests/unit/test_dev_migration_rehearsal.py \
	tests/unit/test_migration_round_trip.py \
	tests/unit/test_architecture_boundaries.py::test_pjm_decomposition_workflows_use_domain_policy_service \
	tests/unit/test_agents_catalog.py \
	tests/unit/test_compare_control_plane_commands.py \
	tests/unit/test_measure_control_plane_commands.py \
	tests/unit/test_canary_judgment.py::test_comparable_candidate_scores_wait_for_promotion_approval \
	tests/unit/test_config_secrets.py \
	tests/unit/test_database_readiness.py \
	tests/unit/test_docker_contracts.py \
	tests/unit/test_webui_compat_api.py \
	tests/unit/test_middleware.py \
	tests/unit/test_outbox_dispatcher_plugins.py \
	tests/unit/test_openproject_collection.py \
	shared/capabilities/sync/tests/unit/test_engine.py \
	shared/capabilities/sync/tests/unit/test_outbox.py \
	shared/capabilities/sync/tests/unit/test_scope_execution_use_cases.py \
	tests/unit/test_tracing.py \
	shared/observability/tests/test_privacy.py \
	tests/unit/test_rust_python_migration_audit.py \
	tests/unit/test_rust_gateway_prod_shadow_preflight.py \
	tests/unit/test_rust_gateway_prod_gate.py \
	tests/unit/test_rust_gateway_contracts.py \
	tests/unit/test_runtime_timeout.py \
	tests/unit/test_runtime_standalone_startup.py::test_runtime_app_subprocess_import_is_isolated \
	shared/control_plane/tests/test_store_factory.py \
	tests/control_plane/test_audit_event_store.py \
	tests/control_plane/test_company_store.py \
	tests/control_plane/test_agent_registry_store.py \
	tests/control_plane/test_prompt_config_store.py \
	tests/control_plane/test_goal_store.py \
	tests/control_plane/test_work_item_store.py \
	tests/control_plane/test_agent_run_store.py \
	tests/control_plane/test_agent_runner_process.py \
	tests/control_plane/test_decision_store.py \
	tests/control_plane/test_artifact_store.py \
	tests/control_plane/test_approval_gate.py \
	tests/control_plane/test_approval_store.py \
	tests/control_plane/test_budget_store.py \
	tests/control_plane/test_evolution_proposal_store.py \
	tests/control_plane/test_runtime_projection_stores.py \
	tests/integration/test_runtime_error_contract.py \
	services/gateways/user_interaction/tests/unit/test_chat_service.py \
	services/gateways/user_interaction/tests/unit/test_deferred_tools_and_denial.py \
	services/gateways/user_interaction/tests/unit/test_engine_migration.py \
	agents/qa_agent/tests/unit/test_acceptance_run_aggregate.py \
	agents/qa_agent/tests/unit/test_acceptance_runner.py \
	agents/qa_agent/tests/unit/test_acceptance_execution_use_cases.py \
	agents/pjm_agent/tests/test_decomposition_approval.py \
	agents/pjm_agent/tests/integration/test_api.py \
	agents/pjm_agent/tests/unit/test_api_use_cases.py \
	agents/pjm_agent/tests/unit/test_decompose.py \
	agents/pjm_agent/tests/unit/test_decomposition_workflow_policy.py \
	agents/pjm_agent/tests/unit/test_event_use_cases.py \
	agents/pjm_agent/tests/unit/test_op_writer.py \
	agents/pjm_agent/tests/unit/test_openproject_write_workflow.py \
	agents/pjm_agent/tests/unit/test_outbox.py \
	agents/pjm_agent/tests/unit/test_requeue_retry.py \
	agents/dev_agent/tests/unit/test_result_collector.py \
	agents/chat_agent/tests/test_pending_bitable_store.py \
	services/gateways/user_interaction/tests/unit/test_bitable.py \
	services/gateways/user_interaction/tests/unit/test_bitable_operations.py \
	services/gateways/user_interaction/tests/unit/test_tools.py \
	agents/requirement_manager/tests/contracts/test_events.py::TestAgentEventContracts::test_update_publishes_valid_event \
	agents/requirement_manager/tests/unit/test_agent_read_use_cases.py \
	agents/requirement_manager/tests/unit/test_event_use_cases.py \
	agents/requirement_manager/tests/unit/test_export_use_cases.py \
	agents/requirement_manager/tests/unit/test_ingest_side_effect_use_cases.py \
	agents/requirement_manager/tests/unit/test_ingest_use_cases.py \
	agents/requirement_manager/tests/unit/test_llm_extraction_response.py \
	agents/requirement_manager/tests/unit/test_meeting_ingest_workflow.py \
	agents/requirement_manager/tests/unit/test_meeting_source_metadata.py \
	agents/requirement_manager/tests/unit/test_prompt_boundaries.py \
	agents/requirement_manager/tests/unit/test_read_query_use_cases.py \
	agents/requirement_manager/tests/unit/test_requirement_extractor.py \
	agents/requirement_manager/tests/unit/test_requirement_mutation_workflow.py \
	agents/requirement_manager/tests/test_routes.py \
	agents/requirement_manager/tests/test_requirement_mutation_api.py \
	agents/requirement_manager/tests/unit/test_request_use_cases.py \
	services/orchestration/coordinator/tests/unit/test_agent_compat.py \
	services/gateways/user_interaction/tests/unit/test_chat_agent_client.py \
	services/gateways/user_interaction/tests/unit/test_webhook.py \
	services/gateways/user_interaction/tests/unit/test_webhook_intake.py \
	services/gateways/user_interaction/tests/unit/test_webhook_processing.py \
	agents/requirement_manager/tests/integrations/feishu \
	shared/integrations/feishu/tests \
	shared/integrations/wecom/tests \
	shared/tests/integration/test_conversation_engine_integration.py::TestFullConversationLifecycle::test_microcompact_then_tool_calls \
	shared/core/tests/test_qa_acceptance.py \
	shared/schemas/tests/test_event_schema_version.py \
	shared/tests/test_event_payloads.py \
	shared/tests/test_agent_client.py \
	agents/requirement_manager/tests/test_grpc_servicer.py

PYTEST_UNIT_PATHS = \
	tests/unit \
	shared/tests/unit \
	shared/infra/tests/test_vector_store.py \
	shared/tests/test_event_payloads.py \
	agents/requirement_manager/tests/integrations/feishu \
	shared/integrations/feishu/tests \
	shared/integrations/wecom/tests \
	agents/requirement_manager/tests/test_grpc_servicer.py

PYTEST_UNIT_FULL_ARGS = \
	tests/unit \
	shared/tests/unit \
	shared/capabilities/*/tests/unit \
	services/*/*/tests/unit \
	agents/*/tests/unit \
	agents/requirement_manager/tests/integrations/feishu \
	shared/integrations/feishu/tests \
	shared/integrations/wecom/tests \
	agents/requirement_manager/tests/test_grpc_servicer.py

PYTEST_INTEGRATION_PATHS = \
	tests/integration \
	shared/tests/integration \
	shared/capabilities/*/tests/integration \
	services/*/*/tests/integration \
	agents/*/tests/integration \
	shared/messaging/outbound/tests/integration

PYTEST_ROADMAP_PATHS = \
	shared/control_plane/tests \
	tests/control_plane \
	shared/evolution/tests \
	tests/unit/test_operational_readiness.py \
	tests/unit/test_control_plane_worker.py \
	tests/unit/test_first_success.py \
	tests/unit/test_llm_control_plane_budget.py \
	tests/unit/test_llm_skill_execution.py \
	tests/unit/test_llm_budget_transport.py \
	shared/tests/unit/test_call_with_recovery.py \
	tests/integration/test_native_executor_contract.py \
	tests/integration/test_native_executor_postgres.py \
	tests/unit/test_native_executor_migration.py \
	tests/unit/test_delivery_handoff.py \
	tests/unit/test_delivery_retention_migration.py \
	tests/unit/test_downgrade_guards.py \
	tests/integration/test_guarded_downgrades.py \
	tests/integration/test_company_reuse_acceptance.py \
	tests/integration/test_evolution_loop_acceptance.py \
	tests/integration/test_recurring_worker_runtime.py \
	tests/integration/test_recurring_work_acceptance.py \
	tests/integration/test_outbox_delivery.py \
	tests/integration/test_bitable_approval.py \
	tests/integration/test_physical_retention.py \
	tests/integration/test_requirement_delivery_handoff.py \
	tests/integration/test_dev_qa_delivery.py \
	agents/qa_agent/tests/integration/test_persistence_recovery.py \
	agents/qa_agent/tests/integration/test_verified_source_postgres.py

PYTEST_E2E_PATHS = \
	tests/e2e \
	agents/requirement_manager/tests/e2e

# === Proto Generation ===

proto: proto-python

proto-python:
	@echo "Generating Python requirements gRPC code..."
	python -m grpc_tools.protoc \
		-I agents/requirement_manager/grpc/proto \
		--python_out=agents/requirement_manager/grpc \
		--grpc_python_out=agents/requirement_manager/grpc \
		agents/requirement_manager/grpc/proto/requirement.proto
	sed -i 's/^import requirement_pb2/from agents.requirement_manager.grpc import requirement_pb2/' \
		agents/requirement_manager/grpc/requirement_pb2_grpc.py
	sed -i '/from google.protobuf.internal import builder as _builder/a\\' \
		agents/requirement_manager/grpc/requirement_pb2.py
	@echo "Python requirements gRPC code generated."

# === Development ===

install:
	pip install -r requirements.txt

setup:
	python -m venv .venv
	.venv/bin/pip install --upgrade pip
	.venv/bin/pip install -r requirements.txt

dev:
	uvicorn agents.requirement_manager.app.main:app --reload --port 8000

grpc-server:
	python -m agents.requirement_manager.grpc.server

# === Testing ===

test: test-public

test-lean:
	python -m tests.lean_conformance

test-public:
	$(PYTEST) -q $(PYTEST_PUBLIC_PATHS)

test-unit:
	$(PYTEST) -q $(PYTEST_UNIT_PATHS)

test-unit-full:
	$(PYTEST) -q $(PYTEST_UNIT_FULL_ARGS)

test-integration:
	$(PYTEST) -q $(PYTEST_INTEGRATION_PATHS)

test-roadmap:
	$(PYTEST) -q $(PYTEST_ROADMAP_PATHS)

test-e2e:
	$(PYTEST) -q $(PYTEST_E2E_PATHS)

test-python-full:
	$(PYTEST) -q

# === Gateway ===

rust-gateway-build:
	cargo build --manifest-path rust/Cargo.toml -p wisdoverse-cell-rust-gateway

rust-gateway-run:
	cargo run --manifest-path rust/Cargo.toml -p wisdoverse-cell-rust-gateway

rust-gateway-test:
	cargo test --manifest-path rust/Cargo.toml

rust-gateway-canary-check:
	python scripts/rust_gateway_shadow_check.py canary

rust-gateway-shadow-check:
	python scripts/rust_gateway_shadow_check.py shadow

rust-gateway-local-shadow-gate:
	RUST_GATEWAY_SHADOW_REPORT="$(RUST_GATEWAY_LOCAL_EVIDENCE_REPORT)" python scripts/rust_gateway_shadow_check.py shadow
	RUST_GATEWAY_PROD_ALLOW_LOCAL_URLS=true RUST_GATEWAY_PROD_EVIDENCE_REPORT="$(RUST_GATEWAY_LOCAL_EVIDENCE_REPORT)" python scripts/rust_gateway_prod_gate.py

rust-gateway-prod-gate:
	python scripts/rust_gateway_prod_gate.py

rust-gateway-prod-shadow-check:
	python scripts/rust_gateway_prod_shadow_preflight.py
	RUST_GATEWAY_SHADOW_REPORT="$(RUST_GATEWAY_PROD_EVIDENCE_REPORT)" python scripts/rust_gateway_shadow_check.py shadow
	RUST_GATEWAY_PROD_EVIDENCE_REPORT="$(RUST_GATEWAY_PROD_EVIDENCE_REPORT)" python scripts/rust_gateway_prod_gate.py

rust-gateway-prod-shadow-config:
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_OBS) $(COMPOSE_PROD) $(COMPOSE_RUST_GATEWAY_PROD_SHADOW) config >/dev/null

rust-gateway-prod-cutover-config:
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_OBS) $(COMPOSE_PROD) config >/dev/null

rust-python-migration-audit:
	python scripts/rust_python_migration_audit.py

rust-python-migration-audit-prod:
	python scripts/rust_python_migration_audit.py --require-prod-evidence

# === Frontend ===

frontend-dev:
	cd frontend && npm run dev

frontend-build:
	cd frontend && npm run build

frontend-lint:
	cd frontend && npm run lint

frontend-test:
	cd frontend && npm test

# === Docker (Cloud-Native) ===


# Compose file paths
COMPOSE_BASE   = -f docker/compose/docker-compose.base.yml
COMPOSE_APP    = -f docker/compose/docker-compose.app.yml
COMPOSE_PROXY  = -f docker/compose/docker-compose.proxy.yml
COMPOSE_OBS    = -f docker/compose/docker-compose.observability.yml
COMPOSE_DEV    = -f docker/compose/docker-compose.override.yml
COMPOSE_PROD   = -f docker/compose/docker-compose.prod.yml
COMPOSE_LOAD   = -f docker/compose/docker-compose.loadtest.yml
COMPOSE_RUST_GATEWAY = -f docker/compose/docker-compose.rust-gateway.yml
COMPOSE_RUST_GATEWAY_SHADOW = -f docker/compose/docker-compose.rust-gateway-shadow.yml
COMPOSE_RUST_GATEWAY_PROD = -f docker/compose/docker-compose.rust-gateway-prod.yml
COMPOSE_RUST_GATEWAY_PROD_SHADOW = -f docker/compose/docker-compose.rust-gateway-prod-shadow.yml
COMPOSE_ROOT = --env-file .env
COMPOSE_INFRA_DEV = --env-file .env

# Development: one user-facing Cell stack. Advanced split-agent compose files
# remain available below for deployment engineering workflows.
up-dev: up

up-dev-rust-gateway:
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_DEV) up -d gateway

up-dev-rust-gateway-shadow:
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_RUST_GATEWAY_SHADOW) up -d gateway rust-gateway-shadow

down-dev: down

# Production (multi-replica + observability + no debug)
up-prod:
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_OBS) $(COMPOSE_PROD) up -d

up-prod-rust-gateway-shadow: rust-gateway-prod-shadow-config
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_OBS) $(COMPOSE_PROD) $(COMPOSE_RUST_GATEWAY_PROD_SHADOW) up -d gateway rust-gateway-shadow

up-prod-rust-gateway: rust-gateway-prod-cutover-config rust-gateway-prod-gate
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_OBS) $(COMPOSE_PROD) up -d

down-prod:
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_OBS) $(COMPOSE_PROD) down

# Infrastructure only (for local code development)
up-infra:
	docker compose $(COMPOSE_INFRA_DEV) up -d postgres redis milvus

down-infra:
	docker compose $(COMPOSE_INFRA_DEV) stop postgres redis milvus

# Default Cell mode
db-bootstrap:
	docker compose $(COMPOSE_ROOT) up -d --wait postgres
	docker compose $(COMPOSE_ROOT) exec -T postgres sh /docker-entrypoint-initdb.d/02-agent-users.sh
	docker compose $(COMPOSE_ROOT) exec -T postgres sh -c 'PGPASSWORD="$${POSTGRES_PASSWORD:-}" psql -v ON_ERROR_STOP=1 --username "$${POSTGRES_USER:-wisdoverse-cell}" --dbname "$${POSTGRES_DB:-wisdoverse-cell}" -f /docker-entrypoint-initdb.d/01-init.sql -f /docker-entrypoint-initdb.d/02-agent-users.sql'

up: db-bootstrap
	docker compose $(COMPOSE_ROOT) up -d

down:
	docker compose $(COMPOSE_ROOT) down

# Logs & Status
logs:
	docker compose $(COMPOSE_ROOT) logs -f traefik web cell gateway

logs-app:
	docker compose $(COMPOSE_ROOT) logs -f cell gateway web

ps:
	docker compose $(COMPOSE_ROOT) ps

# Build
build:
	docker compose $(COMPOSE_ROOT) build cell gateway web

build-no-cache:
	docker compose $(COMPOSE_ROOT) build --no-cache cell gateway web

# Scaling
scale-gateway: ## Scale Gateway replicas (usage: make scale-gateway N=5)
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) up -d --scale gateway=$(N) --no-recreate

scale-ai-core: ## Scale requirement manager agent replicas (ai-core runtime id; usage: make scale-ai-core N=5)
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) up -d --scale ai-core=$(N) --no-recreate

scale-web: ## Scale Web frontend replicas (usage: make scale-web N=3)
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) up -d --scale web=$(N) --no-recreate


# Monitoring (optional — needs base for infra exporters)
monitoring-up:
	docker compose $(COMPOSE_BASE) $(COMPOSE_OBS) up -d

monitoring-down:
	docker compose $(COMPOSE_BASE) $(COMPOSE_OBS) down

logs-obs:
	docker compose $(COMPOSE_OBS) logs -f

# Load Testing (k6)
load-smoke: ## Run k6 smoke test (10 VUs, 1 min)
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_LOAD) run --rm -e K6_SCRIPT=k6_smoke.js k6

load-test: ## Run k6 load test (100 VUs, 8 min)
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_LOAD) run --rm -e K6_SCRIPT=k6_load.js k6

load-stress: ## Run k6 stress test (up to 500 VUs, 13 min)
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_LOAD) run --rm -e K6_SCRIPT=k6_stress.js k6

load-spike: ## Run k6 spike test (10→500→10 VUs)
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_LOAD) run --rm -e K6_SCRIPT=k6_spike.js k6

# Testing
.PHONY: docker-test
docker-test:
	docker compose -p "$(or $(COMPOSE_PROJECT_NAME),wisdoverse-cell)-smoke" -f docker-compose.test.yml up --build --exit-code-from test-runner

# Restart
restart:
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) restart

# OpenAPI snapshots — regenerate docs/api/openapi/<runtime>-v1.json.
# Used by the architecture-review checklist to surface contract drift
# in PR diffs.
openapi-snapshots:
	python scripts/generate_openapi_snapshots.py

# Migration round-trip — runs alembic upgrade head, downgrade base,
# then upgrade head against $TEST_DATABASE_URL. Requires the test
# database to be reachable (default postgres on 127.0.0.1:5433).
# Stage 5 item 5 per docs/architecture/migration-plan.md.
migration-test:
	bash scripts/migration_round_trip.sh

.PHONY: migration-rehearse-dev
# Candidate chain only; real PostgreSQL loss/restore, no runtime cutover.
migration-rehearse-dev:
	python -m scripts.dev_migration_rehearsal --report "$(DEV_MIGRATION_REHEARSAL_REPORT)"

# Static type check — Stage 5 item 3 per
# docs/architecture/migration-plan.md. Scope is the `files` list in
# pyproject.toml [tool.mypy]. Expand the list one module at a time as
# more code becomes typed.
# Requires: pip install -r requirements-dev.txt
typecheck:
	python -m mypy

python-dependency-audit:
	bash scripts/python_dependency_audit.sh

# Split-deployment smoke — Stage 4 pre-condition #4 per
# docs/architecture/migration-plan.md. Brings up infra + one runtime
# under the `split-agents` Compose profile, polls /ready, runs a
# /agent/request smoke. Use to satisfy "non-prod deployment proves
# the split" locally, without booking a separate staging environment.
split-deploy-dev:
	RUNTIME=dev-agent bash scripts/split_deploy_smoke.sh

split-deploy-qa:
	RUNTIME=qa-agent bash scripts/split_deploy_smoke.sh

split-deploy-pjm:
	RUNTIME=pjm-agent bash scripts/split_deploy_smoke.sh

split-deploy-requirement:
	RUNTIME=requirement-manager bash scripts/split_deploy_smoke.sh

# Cleanup
clean:
	docker compose $(COMPOSE_ROOT) down -v --remove-orphans 2>/dev/null || true
	docker compose $(COMPOSE_BASE) $(COMPOSE_APP) $(COMPOSE_PROXY) $(COMPOSE_OBS) down -v --remove-orphans 2>/dev/null || true
	docker system prune -f

# === Help ===

help:
	@echo "=== Wisdoverse Cell Makefile ==="
	@echo ""
	@echo "Development:"
	@echo "  make setup           - Create .venv and install Python dependencies"
	@echo "  make install         - Install Python dependencies"
	@echo "  make dev             - Run Python API server (hot-reload)"
	@echo "  make grpc-server     - Run Python gRPC server"
	@echo "  make test            - Run all tests"
	@echo ""
	@echo "Proto Generation:"
	@echo "  make proto           - Generate all protobuf code"
	@echo ""
	@echo "Gateway:"
	@echo "  make rust-gateway-build - Build Rust gateway"
	@echo "  make rust-gateway-run   - Run Rust gateway"
	@echo "  make rust-gateway-test  - Test Rust gateway"
	@echo "  make rust-gateway-canary-check - Probe Rust gateway health/readiness"
	@echo "  make rust-gateway-shadow-check - Compare baseline and shadow Rust gateway probes"
	@echo "  make rust-gateway-local-shadow-gate - Generate and validate local shadow evidence"
	@echo "  make rust-gateway-prod-gate - Validate production Rust gateway evidence"
	@echo "  make rust-gateway-prod-shadow-check - Generate and validate production shadow evidence"
	@echo "  make rust-gateway-prod-shadow-config - Validate production Rust shadow Compose config"
	@echo "  make rust-gateway-prod-cutover-config - Validate production Rust default Compose config"
	@echo "  make rust-python-migration-audit - Audit Rust + Python migration artifacts"
	@echo ""
	@echo "Docker (Cloud-Native):"
	@echo "  make up              - Start Wisdoverse Cell locally"
	@echo "  make down            - Stop Wisdoverse Cell locally"
	@echo "  make up-dev          - Alias for make up"
	@echo "  make up-dev-rust-gateway - Start canonical Rust gateway"
	@echo "  make up-dev-rust-gateway-shadow - Start canonical Rust gateway plus Rust shadow gateway"
	@echo "  make up-prod         - Start prod environment with Rust gateway"
	@echo "  make up-prod-rust-gateway-shadow - Start production Rust gateway plus production Rust shadow gateway"
	@echo "  make up-prod-rust-gateway - Start prod environment with Rust gateway after evidence gate"
	@echo "  make up-infra        - Start infrastructure only"
	@echo "  make down-dev        - Alias for make down"
	@echo "  make down-prod       - Stop prod environment"
	@echo "  make logs            - Follow all logs"
	@echo "  make ps              - Show running containers"
	@echo "  make build           - Build Docker images"
	@echo "  make scale-gateway N=5  - Scale Gateway replicas"
	@echo "  make scale-ai-core N=5  - Scale requirement manager agent replicas (ai-core runtime id)"
	@echo "Monitoring:"
	@echo "  make monitoring-up   - Start observability stack (with infra)"
	@echo "  make monitoring-down - Stop observability stack"
	@echo "  make logs-obs        - Follow observability logs"
	@echo ""
	@echo "Load Testing (k6):"
	@echo "  make load-smoke      - Smoke test (10 VUs, 1 min)"
	@echo "  make load-test       - Load test (100 VUs, 8 min)"
	@echo "  make load-stress     - Stress test (up to 500 VUs, 13 min)"
	@echo "  make load-spike      - Spike test (10→500→10 VUs)"
	@echo ""
	@echo "Cleanup:"
	@echo "  make clean           - Remove all containers, volumes, prune"
