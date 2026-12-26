# ADR-0007: Rust and Python Backend Migration

## Status

Accepted. Rust owns the default edge routes. The Go rollback path has been removed.

## Context

Wisdoverse Cell runs Python FastAPI agent services, support capability modules,
and shared runtime infrastructure, with a Rust/Axum gateway handling edge HTTP
and webhook traffic. The repository architecture already requires service
boundaries, ports/adapters, and event contracts, so runtime language can change
behind stable HTTP, gRPC, and EventBus contracts.

The project should move toward a Rust + Python backend without converting the
AI agent runtime into Rust prematurely.

## Decision

Use a two-plane backend:

- Rust edge plane: API gateway, webhook ingress, authentication/rate limiting,
  request hardening, gRPC/HTTP clients, and future EventBus bridge workers.
- Python agent plane: business runtime agents, support capability modules,
  LLM orchestration, control-plane ledger, adapters, prompts, and fast-changing
  product workflows.

The canonical `gateway` Compose service uses the Rust gateway image in local
and production-style topologies. Rust must continue to preserve the existing
`GATEWAY_*` environment variable contract and public route boundaries while it
owns the edge path.

## Migration Stages

1. Keep the canonical Compose `gateway` service on Rust for development and
   production-style deployments.
2. Keep the Python agent plane as the product workflow and LLM orchestration
   runtime.
3. Remove the old Go gateway implementation, toolchain CI job, and rollback
   Compose overlays.
4. Use Rust shadow/canary checks for release evidence and incident drills.
5. Consider Rust EventBus bridge workers only after the Rust edge plane remains
   stable as the default runtime.

## Non-Goals

- Do not rewrite `AgentRuntime`, `create_agent_app()`, or business agents in
  Rust as part of gateway ownership.
- Do not migrate `shared/control_plane` durable ledger code until the Rust edge
  plane has production evidence.
- Do not rename stable runtime identifiers as part of language migration.

## Verification

The Rust gateway slice includes route boundaries, stable `GATEWAY_*`
configuration loading, Feishu signature verification, Feishu
AES-CBC encrypted payload decoding, WeCom SHA1 URL verification, and WeCom
AES-CBC message decoding. It also includes the Redis-backed gateway state
foundation for message deduplication, event deduplication, and conversation
sessions, with an in-memory fallback for local standalone gateway runs. The
Rust gateway now also generates a tonic/prost client from the existing
`requirement.proto` contract and wires `/ready` to the Python requirement
manager `HealthCheck` RPC without renaming the legacy `GATEWAY_GRPC_AI_SERVICE_ADDR`
environment variable. It also owns the command matcher contract and executes
Feishu and WeCom text-message requirement skills through the
Python requirement gRPC service with duplicate message suppression. The Rust
gateway also preserves the `GATEWAY_RATELIMIT_*` configuration contract with
an async token-bucket middleware for edge request protection. Feishu
requirement-skill outbound cards are now rendered in Rust and delivered through
the Feishu Open API client with tenant-token caching. WeCom requirement-skill
text and markdown responses are also rendered in Rust and delivered through
the WeCom `message/send` API with access-token caching. Feishu requirement
card callbacks for confirm, reject, and list pagination now execute against
the Python requirement gRPC service and preserve the gateway response shape for
both v2 `card.action.trigger` and legacy `card_action` callbacks.

The Rust gateway owns both Feishu webhook aliases.
It sends signed private text outside requirement commands to `POST /api/v1/chat-agent/requests` on the configured Chat Agent.
The normalized request uses `chat_user_assistant`, the original user and chat IDs, trace headers and both configured service credentials.
The gateway sends a nonempty reply to that user's `open_id` as a plain text card with forwarding disabled.
The [operator guide](../runbooks/product-governance.md#verify-private-feishu-replies) describes bounded delivery and recovery.

Feishu PJM decomposition
approval and rejection card callbacks now forward to the Python PJM agent
through `/api/v1/pm/decompose/{wp_id}/{action}` with the same internal service
key contract and return Rust-rendered result cards.

The Rust gateway verifies signed Bitable decisions and forwards them to the Chat Agent through `/api/bitable/{confirm,create,reject}`.
It passes the operator ID, proposal ID and both configured service credentials.
It suppresses repeated confirmations from the same operator for 30 seconds when its cache is available.
The [Chat Agent](../runbooks/product-governance.md#recover-a-bitable-decision) owns the pending proposal and consumes it before the decision takes effect.

The Rust gateway propagates `X-Request-ID` and `X-Trace-ID` and generates missing IDs.
Its access log uses a gateway-generated ID for both `request_id` and `trace_id`.
When the caller omits its request ID, the response uses that generated ID.
Completion records include the route template, method, status, response size and elapsed time.
Unknown routes and methods use `unmatched` and `OTHER`.
The subscriber accepts only gateway events. Connection addresses and raw callback values stay out of these records.

WeCom `template_card_event` callbacks parse the existing `EventKey` contract for requirement confirmation, rejection, listing and help.
Confirmation and rejection update the original card through `message/update_template_card` when `ResponseCode` is present.

The migration slice is verified by:

```bash
cargo fmt --manifest-path rust/Cargo.toml --check
make rust-gateway-test
cargo clippy --manifest-path rust/Cargo.toml --all-targets -- -D warnings
make rust-gateway-build
make up-dev
RUST_GATEWAY_URL=http://127.0.0.1:8080 make rust-gateway-canary-check
GATEWAY_PORT=18081 make up-dev-rust-gateway-shadow
LEGACY_GATEWAY_URL=http://127.0.0.1:18081 \
  RUST_GATEWAY_URL=http://127.0.0.1:18080 \
  make rust-gateway-shadow-check
LEGACY_GATEWAY_URL=http://127.0.0.1:18081 \
  RUST_GATEWAY_URL=http://127.0.0.1:18080 \
  make rust-gateway-local-shadow-gate
GATEWAY_HOST=gateway.prod.company.com \
RUST_GATEWAY_SHADOW_HOST=gateway-shadow.prod.company.com \
  make rust-gateway-prod-shadow-config
GATEWAY_HOST=gateway.prod.company.com \
  make rust-gateway-prod-cutover-config
GATEWAY_HOST=gateway.prod.company.com \
RUST_GATEWAY_SHADOW_HOST=gateway-shadow.prod.company.com \
  make up-prod-rust-gateway-shadow
LEGACY_GATEWAY_URL=https://gateway.prod.company.com \
  RUST_GATEWAY_URL=https://gateway-shadow.prod.company.com \
RUST_GATEWAY_PROD_EVIDENCE_REPORT=/path/to/prod-shadow-report.json \
  make rust-gateway-prod-shadow-check
RUST_GATEWAY_PROD_EVIDENCE_REPORT=/path/to/prod-shadow-report.json \
  make rust-gateway-prod-gate
make rust-python-migration-audit
docker compose -f docker/compose/docker-compose.base.yml \
  -f docker/compose/docker-compose.app.yml \
  -f docker/compose/docker-compose.proxy.yml \
  config
docker compose -f docker/compose/docker-compose.base.yml \
  -f docker/compose/docker-compose.app.yml \
  -f docker/compose/docker-compose.proxy.yml \
  -f docker/compose/docker-compose.observability.yml \
  -f docker/compose/docker-compose.prod.yml \
  config
docker build -f rust/gateway/Dockerfile -t wisdoverse/cell-rust-gateway:local .
```

The canary and shadow targets produce evidence reports under `.artifacts/` by
default. `rust-gateway-local-shadow-gate` runs the same report through the
evidence validator with local URLs explicitly allowed, which makes rollback
comparison drills repeatable without weakening the production gate. Production
rollout evidence still requires running the same checks against real public
listeners and attaching the generated reports to the release record.
`up-prod-rust-gateway-shadow` keeps `gateway` on Rust and adds a separate
`rust-gateway-shadow` service with the prebuilt Rust image and a Traefik route
bound to `RUST_GATEWAY_SHADOW_HOST`.
`up-prod-rust-gateway` depends on `rust-gateway-prod-gate`, which requires a
fresh globally routable evidence report with successful health and `ok`
readiness before running the default Rust production topology.
`rust-gateway-prod-shadow-check` runs a preflight that requires explicit,
distinct, globally routable base URLs for the baseline and shadow Rust gateways
before it writes the production evidence report. Path-scoped URLs, query
strings, and fragments are rejected.

GitHub Actions now runs the Rust gateway format, test, clippy, build, and
Docker build checks as a first-class CI job so Rust/Python migration regressions
do not depend on one-off local verification. `tests/unit/test_rust_gateway_contracts.py`
locks the public Rust gateway route table and asserts that the Rust gateway CI
job remains enabled.
`scripts/rust_python_migration_audit.py` provides a repo-local completion audit
for the Rust + Python backend default and can be promoted to a production audit
with `--require-prod-evidence`.
