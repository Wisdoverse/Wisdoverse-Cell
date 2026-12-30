# Wisdoverse Cell Operations Guide

Last updated: 2026-10-01

This runbook describes local development, production-style Docker operation,
health checks, scaling, observability, and control-plane runtime switches.
English is the primary language for operational documentation.

## 1. Deployment Modes

The default local Docker entrypoint is the root `docker-compose.yml` plus
`docker-compose.override.yml`. It presents Wisdoverse Cell as a product-level
stack: `cell`, `gateway`, `web`, `traefik`, and infrastructure. The individual
Python agents and support modules run inside `cell` by default.

Advanced deployment engineering workflows can still use the layered Compose
files under `docker/compose/`:

| Layer | File | Responsibility |
|-------|------|----------------|
| Base infrastructure | `docker-compose.base.yml` | PostgreSQL, PgBouncer, Redis, NATS, Milvus |
| Application | `docker-compose.app.yml` | Application services: web, gateway, real runtime agents, and support capabilities |
| Proxy | `docker-compose.proxy.yml` | Traefik reverse proxy |
| Observability | `docker-compose.observability.yml` | Prometheus, Grafana, Loki, Tempo, exporters |
| Development override | `docker-compose.override.yml` | Exposed debug ports, single replicas |
| Production override | `docker-compose.prod.yml` | Prebuilt images, rolling updates, replicas |
| Load testing | `docker-compose.loadtest.yml` | k6 profiles |

Common modes:

| Mode | Command | Use case |
|------|---------|----------|
| Development stack | `make up` | Local Cell stack with infrastructure, web, gateway, and Traefik ingress |
| Development alias | `make up-dev` | Alias for `make up` |
| Infrastructure only | `make up-infra` | Run Python/Rust/Node processes locally against shared infra |
| Production-style stack | `make up-prod` | Production-like Compose topology |
| Evidence-gated Rust gateway deploy | `make up-prod-rust-gateway` | Production-like stack using the default prebuilt Rust gateway image after evidence validation |
| Observability | `make monitoring-up` | Prometheus/Grafana/Loki/Tempo stack |

## 2. Local Development

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
make up-infra
make dev
```

Additional services:

```bash
make rust-gateway-run
make frontend-dev
```

Default local endpoints:

| Surface | URL |
|---------|-----|
| Compose ingress and frontend | `http://localhost` |
| Compose API docs | `http://localhost/docs` when `DEBUG=true` |
| Traefik dashboard | `http://localhost:8081/dashboard/` |
| Local frontend dev server | `http://localhost:3000` when running `make frontend-dev` |
| Grafana | `http://localhost:3001` when running `make monitoring-up` |

## 3. Production-Style Settings

Required environment values for production-like deployments:

```bash
POSTGRES_PASSWORD=<strong-password>
CHAT_AGENT_DB_PASSWORD=<strong-password>
PM_AGENT_DB_PASSWORD=<strong-password>
SYNC_MODULE_DB_PASSWORD=<strong-password>
ANALYSIS_MODULE_DB_PASSWORD=<strong-password>
QA_AGENT_DB_PASSWORD=<strong-password>
DEV_AGENT_DB_PASSWORD=<strong-password>
EVOLUTION_MODULE_DB_PASSWORD=<strong-password>
AUTH_SECRET=<nextauth-secret>
REGISTRY=registry.example.com/
VERSION=1.0.0
TRAEFIK_ACME_EMAIL=ops@example.com
OPENAI_API_KEY=<openai-api-key-for-openai-models>
# Or set ANTHROPIC_API_KEY / OPENROUTER_API_KEY / GEMINI_API_KEY for those LiteLLM routes.
FEISHU_APP_ID=cli_xxxx
FEISHU_APP_SECRET=xxxx
FEISHU_VERIFICATION_TOKEN=xxxx
FEISHU_ENCRYPT_KEY=xxxx
ALERTMANAGER_FEISHU_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/xxxx
```

Production expectations:

- `DEBUG=false`
- `LOG_LEVEL=INFO`
- `LOG_FORMAT=json`
- Infrastructure ports are not exposed publicly.
- Traefik is the public ingress. The production overlay configures Traefik
  static settings through CLI arguments, exposes `websecure` on `HTTPS_PORT`,
  and uses the `letsencrypt` ACME resolver. `TRAEFIK_ACME_EMAIL` must be set,
  and the `traefik_letsencrypt` volume must be preserved across deployments so
  gateway shadow checks validate public HTTPS with a trusted certificate.
- `INTERNAL_TRANSPORT_PROTECTION` is declared for production. Use
  `trusted_private_network` only when all inter-agent HTTP traffic stays inside
  a private container or cluster network. Use `service_mesh` or `mtls` when any
  internal path crosses an untrusted network.
- Local execution adapters are disabled unless explicitly reviewed.
- Default development passwords are replaced before deployment.
- `FEISHU_VERIFY_SIGNATURE=true` and `FEISHU_ENCRYPT_KEY` is populated before
  exposing Feishu webhook routes. Ordinary callbacks with missing or invalid
  signature headers must fail before event dispatch. Encrypted URL verification
  challenges may arrive without signature headers; those are accepted only after
  successful AES-CBC decryption with `FEISHU_ENCRYPT_KEY`.

### 3.1 LLM Provider Selection

All agents call models through `shared.infra.llm_gateway.LLMGateway`. LiteLLM is
the only supported runtime provider boundary.

```bash
# Use a funded route compatible with built-in chat, summary and evolution temperatures.
LLM_PROVIDER=litellm
DEFAULT_MODEL=openai/gpt-4o-mini
CHAT_MODEL=openai/gpt-4o-mini
SUMMARY_MODEL=openai/gpt-4o-mini
OPENAI_API_KEY=<openai-api-key>
```

Production checks the decomposition model separately.
The [default configuration](../../shared/config.py) selects Claude for decomposition.
Provide `ANTHROPIC_API_KEY` for that default, even with the three OpenAI settings above.
For OpenAI-only deployments, also pass `DECOMPOSE_MODEL=openai/gpt-4o-mini` to the runtime.
The bundled Compose environment does not forward `DECOMPOSE_MODEL` automatically.

Model names follow LiteLLM's `provider/model-name` convention, for example
`openai/gpt-5`, `anthropic/claude-sonnet-4-20250514`, or
`openrouter/google/gemini-2.5-pro`. Native Claude names such as
`claude-sonnet-4-20250514` are still normalized to
`anthropic/claude-sonnet-4-20250514` for compatibility.

Docker Compose passes the common LiteLLM provider keys into Python agent
containers: `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`, and
`GOOGLE_API_KEY`. Add additional provider keys to the Compose `x-llm-env`
anchor when a new provider is promoted to production use.

### 3.2 Model calls with budget holds

Set `CONTROL_PLANE_LLM_BUDGET_ENFORCED=true` only after the [ledger upgrade](../runbooks/product-governance.md#upgrade-and-rollback).
Choose a company, scope and period that match one active policy.
The default scope is the agent. The default period is daily.
Without a matching policy, the gateway does not reserve funds.

For a matching policy, `complete` and `create_messages` use the following nonstreaming routes.

| Provider | Model name | Public endpoint |
| --- | --- | --- |
| Anthropic | Native or provider-prefixed Claude models | `api.anthropic.com/v1/messages` |
| OpenAI | `openai/gpt-5`, `openai/gpt-5-mini`, `openai/gpt-4o-mini` | `api.openai.com/v1/chat/completions` |
| Gemini | `gemini/gemini-*` | `generativelanguage.googleapis.com/v1beta/models/{model}:generateContent` |
| OpenRouter | `openrouter/{provider}/{model}` | `openrouter.ai/api/v1/chat/completions` |

Use the provider's own credential and a positive finite timeout.
Choose a finite temperature.
Use GPT-5 and GPT-5 mini only when the caller sets temperature to `1` or omits it.
The gateway defaults to `0`. Chat and summaries use that default.
Reflection and candidate generation normally request `0.2` and `0.3`.
The funded gateway refuses incompatible models and temperatures before dispatch.
Check the frozen model and temperature for each skill before enabling enforcement.
The gateway converts tool definitions before committing a hold.
A local conversion error stops the request without reserving funds.
Each attempt permits one POST to the selected endpoint. SDK retries and redirect following are disabled.
Custom proxies, routing overrides and unqualified models can cause admission refusal.
Only isolated tests should use the HTTP loopback exception. Use synthetic credentials in those tests.

The [transport tests](../../tests/unit/test_llm_budget_transport.py) use the pinned LiteLLM version and local HTTP servers.
Repeat them before upgrading LiteLLM or its provider clients.
They establish request counts and response handling. They do not measure provider billing or model availability.

Automatic evolution makes separate background calls for reflection and candidate generation.
For agent budgets, configure policies for `evolution-reflector` and `evolution-optimizer`.
Both actors use the deployment company and retain the triggering trace ID when available.
Goal and work item budgets require a matching scope from the triggering run.
An enforced call without that scope stops before dispatch.
Background charges omit the foreground run ID. They never increase the completed run's cost.
Native execution still blocks nested paid calls.

## 4. Service Topology

| Service | Internal port | Purpose |
|---------|---------------|---------|
| PostgreSQL | `5432` | Durable storage |
| PgBouncer | `6432` | Database connection pooling |
| Redis | `6379` | EventBus, cache, sessions, budget state |
| NATS | `4222`, `8222` | Optional durable event streaming |
| Milvus | `19530`, `9091` | Vector storage and health |
| Requirement manager agent (`ai-core` runtime id) | `8000`, `50051` | FastAPI/gRPC service |
| Sync support capability | `8010` | OpenProject and Feishu sync |
| Analysis support capability | `8011` | Reports and risk checks |
| PJM agent | `8012` | Decomposition, alerts, reports |
| Chat agent | `8013` | Chat runtime; user-interaction gateway compatibility entry during ADR-0010 cutover |
| QA agent | `8014` | Acceptance checks |
| Dev agent | `8015` | AgentForge-backed delivery |
| Evolution support capability | `8016` | Self-evolution analysis and recommendations |
| Gateway | `8080` | Rust API gateway and webhook entry points |
| Web | `3000` | Next.js frontend |
| Traefik | `80`, `443`, `8081` | Ingress and dashboard |

## 4.1 Docker Images

The repository publishes three release images on tagged `v*` pushes via
`.github/workflows/release-images.yml`:

| Image | Source | Roles |
|-------|--------|-------|
| `ghcr.io/wisdoverse/cell-agents` | `docker/Dockerfile.agents` | Every Python agent and capability bundled into a single image. `cell` starts the full local runtime; individual role commands are reserved for split-agent deployments and debugging. |
| `ghcr.io/wisdoverse/cell-rust-gateway` | `rust/gateway/Dockerfile` | Rust + Axum API gateway. |
| `ghcr.io/wisdoverse/cell-web` | `frontend/Dockerfile` | Next.js operator console. |

The unified `cell-agents` image is the canonical Python runtime artifact. It
ships every agent and module so a single tagged release can run the default
`cell` container or advanced split-agent containers. The entrypoint dispatcher
in `docker/agents-entrypoint.sh` accepts `cell` for the full runtime and also
accepts individual role commands for specialized operations.

| Role | Package | Default port |
|------|---------|--------------|
| `ai-core` (alias `requirement-manager`) | `agents.requirement_manager` | 8000 |
| `sync-module` | `shared.capabilities.sync` | 8010 |
| `analysis-module` | `shared.capabilities.analysis` | 8011 |
| `evolution-module` | `shared.capabilities.evolution` | 8016 |
| `pjm-agent` | `agents.pjm_agent` | 8012 |
| `chat-agent` | `agents.chat_agent` | 8013 |
| `user-interaction-gateway` (compatibility entry during ADR-0010 cutover) | `services.gateways.user_interaction` | 8013 |
| `qa-agent` | `agents.qa_agent` | 8014 |
| `dev-agent` | `agents.dev_agent` | 8015 |

Build the image locally with:

```bash
docker build -t wisdoverse/cell-agents:dev -f docker/Dockerfile.agents .
docker run --rm wisdoverse/cell-agents:dev help
docker run --rm -p 8000:8000 wisdoverse/cell-agents:dev cell
```

Pull the prebuilt release image instead of building locally:

```bash
docker pull ghcr.io/wisdoverse/cell-agents:1.0.0
docker run --rm -p 8014:8014 ghcr.io/wisdoverse/cell-agents:1.0.0 qa-agent
```

Override env knobs:

| Env | Default | Purpose |
|-----|---------|---------|
| `WISDOVERSE_AGENT` | (unset) | Role to start when no positional argument is given. |
| `WISDOVERSE_BIND_PORT` | per-role default | Override the gunicorn bind port. |
| `WISDOVERSE_APP_PATH` | per-role default | Override the ASGI app import path. |
| `GUNICORN_WORKERS` | `1` | gunicorn worker count. |
| `GUNICORN_EXTRA_ARGS` | (empty) | Verbatim extra gunicorn flags. |

Dependency layering:

- `docker/requirements/agent-base.txt` is the shared runtime baseline (FastAPI,
  Uvicorn, Gunicorn, control-plane clients, EventBus, metrics, tracing).
- Each agent and capability ships its own `requirements.txt`. The unified
  builder installs the union so every role starts cold without extra pip work.
- Root `requirements.txt` remains the local development and CI dependency set
  (includes test/build tooling) and is not used by production runtime images.
- `.dockerignore` excludes test trees from the build context.
- Requirement vector-search dependencies are optional because the
  `sentence-transformers` stack is heavy. Build with
  `--build-arg INSTALL_VECTOR_DEPS=true` only when local Milvus semantic
  indexing is required.

## 5. Health Checks

Every `create_agent_app()` service exposes:

```bash
curl -f http://localhost:<port>/health
curl -f http://localhost:<port>/health/ready
```

Detailed health/status routes require the internal key:

```bash
curl -H "X-Internal-Key: $INTERNAL_SERVICE_KEY" \
  http://localhost:<port>/health/ready/detail

curl -H "X-Internal-Key: $INTERNAL_SERVICE_KEY" \
  http://localhost:<port>/status
```

The database health stores run `SELECT 1` in a primary database session.
The session must close successfully before the probe reports success.
On failure, the store logs its event name and the exception type.
Each runtime applies its own readiness rules for other dependencies.
Verify schema migrations and external providers separately.

Channel Gateway keeps `/health` public for liveness. Adapter inventory and
adapter-detail health expose runtime platform state and require the internal
key:

```bash
curl -H "X-Internal-Key: $INTERNAL_SERVICE_KEY" \
  http://localhost:<channel-gateway-port>/health/adapters

curl -H "X-Internal-Key: $INTERNAL_SERVICE_KEY" \
  http://localhost:<channel-gateway-port>/api/admin/adapters
```

Gateway health:

```bash
curl -f http://localhost:8080/health
curl -f http://localhost:8080/ready
```

Rust gateway canary check:

```bash
RUST_GATEWAY_URL=http://127.0.0.1:8080 make rust-gateway-canary-check
```

Rust gateway shadow check against the canonical Rust gateway:

```bash
GATEWAY_PORT=18081 make up-dev-rust-gateway-shadow

LEGACY_GATEWAY_URL=http://127.0.0.1:18081 \
RUST_GATEWAY_URL=http://127.0.0.1:18080 \
make rust-gateway-shadow-check

LEGACY_GATEWAY_URL=http://127.0.0.1:18081 \
RUST_GATEWAY_URL=http://127.0.0.1:18080 \
make rust-gateway-local-shadow-gate
```

Both checks write a JSON evidence report to
`.artifacts/rust-gateway-shadow-check.json` by default. Override the report path
with `RUST_GATEWAY_SHADOW_REPORT=/path/to/report.json` when collecting
wider comparison or production canary evidence. `rust-gateway-local-shadow-gate`
writes to `.artifacts/rust-gateway-local-shadow-check.json` by default and then
runs the evidence validator with `RUST_GATEWAY_PROD_ALLOW_LOCAL_URLS=true`;
this is only a local drill and cannot satisfy the production gate. The
shadow compose target does not load the local development port override, so it
does not claim host Redis, PostgreSQL, NATS, or Milvus ports. If host `8080` is
already in use, start the shadow stack with `GATEWAY_PORT=<free-port>` and pass
the same port through `LEGACY_GATEWAY_URL` as the baseline listener.

Rust gateway production config and shadow checks:

```bash
make rust-python-migration-audit

# Run these from an environment where production secrets from `.env` are loaded.
REGISTRY=registry.company.com/ VERSION=<release> \
GATEWAY_HOST=gateway.prod.company.com \
RUST_GATEWAY_SHADOW_HOST=gateway-shadow.prod.company.com \
make rust-gateway-prod-shadow-config

REGISTRY=registry.company.com/ VERSION=<release> \
GATEWAY_HOST=gateway.prod.company.com \
make rust-gateway-prod-cutover-config

REGISTRY=registry.company.com/ VERSION=<release> \
GATEWAY_HOST=gateway.prod.company.com \
RUST_GATEWAY_SHADOW_HOST=gateway-shadow.prod.company.com \
make up-prod-rust-gateway-shadow

LEGACY_GATEWAY_URL=https://gateway.prod.company.com \
RUST_GATEWAY_URL=https://gateway-shadow.prod.company.com \
RUST_GATEWAY_PROD_EVIDENCE_REPORT=/path/to/prod-shadow-report.json \
make rust-gateway-prod-shadow-check

RUST_GATEWAY_PROD_EVIDENCE_REPORT=/path/to/prod-shadow-report.json \
make rust-gateway-prod-gate

REGISTRY=registry.company.com/ VERSION=<release> \
RUST_GATEWAY_PROD_EVIDENCE_REPORT=/path/to/prod-shadow-report.json \
make up-prod-rust-gateway
```

1Panel OpenResty shadow evidence can be used when this host already owns public
HTTP/HTTPS through 1Panel and Compose must not bind ports `80` or `443`. Add two
temporary OpenResty server files under `/opt/1panel/www/conf.d/`, register the
same hostnames in `/opt/1panel/apps/openresty/openresty/1pwaf/data/conf/sites.json`,
and disable WAF for those two temporary site records. The current local drill
uses:

```bash
GATEWAY_HOST=<gateway-hostname> \
LEGACY_GATEWAY_URL=https://<gateway-hostname> \
RUST_GATEWAY_SHADOW_HOST=<rust-gateway-shadow-hostname> \
RUST_GATEWAY_URL=https://<rust-gateway-shadow-hostname> \
make rust-gateway-prod-shadow-check

make rust-python-migration-audit-prod
```

Substitute `<gateway-hostname>` and `<rust-gateway-shadow-hostname>` with the
two hostnames you reserved in OpenResty for the legacy and shadow listeners.

Both OpenResty server blocks must route `/health`, `/ready`, and webhook paths
to the base listener without adding a path prefix. The baseline host proxies to
the canonical Rust gateway listener, and the shadow host proxies to the Rust
shadow listener.

`up-prod-rust-gateway` runs the standard production topology after evidence
validation, so the canonical `gateway` service uses the prebuilt
`wisdoverse/cell-rust-gateway` image and keeps local builds disabled. It depends on
`rust-gateway-prod-gate`, which rejects stale reports, local or private-network
evidence, failed checks, and `degraded` readiness unless explicitly overridden
for a non-production drill. `rust-gateway-prod-shadow-check` is the preferred
production evidence command because it writes the report and validates it in
one step. It also refuses to run unless both gateway URLs are explicitly set,
globally routable, distinct base URLs without paths, query strings, or
fragments. Hostnames must resolve to global addresses; localhost, private IPs,
placeholder domains, unresolved hostnames, and DNS aliases that resolve back to
local or private addresses are rejected, so the command cannot overwrite a
release report with local probe output.

For shadow evidence, `GATEWAY_HOST` must match the host portion of
`LEGACY_GATEWAY_URL`; that variable now names the baseline gateway listener.
Use `up-prod-rust-gateway-shadow` when production or staging needs a controlled
comparison between the canonical Rust gateway and a Rust shadow listener. That
target keeps `gateway` on Rust, adds a separate `rust-gateway-shadow` service
from the same prebuilt Rust image, and routes the shadow listener through
Traefik with `RUST_GATEWAY_SHADOW_HOST`.

### 5.1 EventBus Pending Replay

Find failed Redis writes with `event_publish_failed`.
Find failed JetStream writes with `nats_event_publish_failed`.
Both diagnostics include `event_id`, `event_type` and `error_type`.
Update log filters that used the earlier `error` field.
Use the event ID to check the owning outbox before a replay.
These publish diagnostics omit broker exception messages.

Redis EventBus consumers use `XREADGROUP` to receive new messages. Each
blocking read lasts at most one second so the consumer can reclaim idle
pending messages with `XAUTOCLAIM`, even with no new traffic. Each stream's
scan resumes from its last cursor and gives new deliveries a turn between
pending batches.

Each recovery request claims one idle entry. The subscriber waits for
the current handler before claiming another entry from any stream.
If the handler stops, unvisited pending entries keep their owner, idle
time and delivery count. Another subscriber can claim them immediately
if they already meet the idle threshold.

The configured count limits each stream's recovery work per poll.
Draining a backlog takes more Redis calls. Initial reads can still deliver
one new entry per stream together. A repeatedly failing listener can
still delay later work.

For a successful handler, the runtime waits until each returned event has
been committed to its owner's outbox or accepted by the broker before
allowing `XACK`. A committed outbox row delegates broker retries to the
owner's dispatcher. When result publication fails before acceptance, the
runtime retries that result once with the same `event_id`. A second failure
leaves the input pending. Handler failures, timeouts, and malformed inputs
are acknowledged after Redis accepts their `dlq.failed` record. A failed
DLQ write leaves the input pending for reclaim. Cancellation closes the
subscription without acknowledging unfinished work.

Relevant settings:

| Setting | Default | Purpose |
|---------|---------|---------|
| `EVENT_BUS_PENDING_CLAIM_IDLE_MS` | `360000` | Minimum pending idle time before another consumer may reclaim a message |
| `EVENT_BUS_PENDING_CLAIM_COUNT` | `10` | Maximum pending messages to reclaim from one stream per poll |
| `EVENT_BUS_PROCESSED_EVENT_TTL_SECONDS` | `604800` | How long a consumer group remembers successfully processed event IDs |
| `EVENT_BUS_PROCESSING_LOCK_TTL_SECONDS` | `360` | In-flight lock TTL used to avoid concurrent duplicate handling of the same `event_id` |

Pending replay provides at-least-once delivery while entries remain in the
stream. Recovery after interruption can run the handler again, including
after some results were accepted. Event handlers must use `event_id` or a
domain-level idempotency key before creating irreversible side effects.

The effective reclaim idle time is never lower than
`EVENT_HANDLER_TIMEOUT_SECONDS + 1s`. This prevents a second consumer from
claiming a message while the first consumer may still be inside its allowed
handler window.

After a valid event reaches a successful result or DLQ write, Redis checks
the processing lease token, stores the processed marker, and acknowledges
the stream entry in one operation. An expired owner cannot record completion
or acknowledge the entry. Loss of the lease is logged as
`event_processing_lock_lost`. Side effects performed before the lease
expired are subject to the handler's idempotency contract.

The processed marker is scoped to `group + event_id` for the configured
idempotency window. A duplicate is acknowledged without refreshing that
window. If another consumer is processing the same `event_id`, the duplicate
remains pending and can be reclaimed later.

The Python CI job runs the Redis acceptance tests against a Redis service.
For local verification against a disposable server, set `TEST_REDIS_URL`.
Run `python -m pytest -q tests/integration/test_redis_event_recovery.py`.

NATS JetStream deployments publish events with `Nats-Msg-Id = event_id` so
producer retries can use JetStream duplicate detection. NATS consumers still
receive at-least-once delivery and must keep handler side effects idempotent by
`event_id` or a domain-level idempotency key. Closing a pull subscription
releases its local inbox. The durable consumer retains unacknowledged messages
for redelivery within the consumer's delivery limit. Cell pulls one message
per serial handler to avoid spending other messages' delivery attempts when
that handler fails. Deploy this pull change against the existing durable to
preserve its delivery history.

JetStream uses the durable's `AckWait` and `MaxDeliver` settings. Cell creates
new durables with a 30-second acknowledgment wait and three delivery attempts.
Inspect maximum-delivery advisories for entries that exhaust their attempts.
Use the [JetStream recovery tests](../../tests/integration/test_nats_event_recovery.py)
to verify that healthy messages still reach the listener after such a failure.

JetStream reports two counts across all subjects on the configured durable.
The event type and group arguments do not narrow either count.

- `get_queue_length` and the `pending` entry in `get_all_queue_lengths` count messages awaiting first delivery.
- `get_pending_count` counts delivered messages awaiting acknowledgment. It returns `-1` when the durable or counter is unavailable.

For example, after one acknowledgment and one interrupted delivery from four messages, two await delivery and one awaits acknowledgment.

`NATS_STREAM_REPLICAS` controls the JetStream stream replica count. Use `1` for
single-node local NATS and `3` for the bundled three-node Compose cluster.

## 6. Scaling

Common scaling commands:

```bash
make scale-ai-core N=5
make scale-gateway N=5
make scale-web N=3
```

Scaling signals:

| Signal | Action |
|--------|--------|
| API P99 latency above 2s and CPU above 80% | Add application replicas |
| Gateway P99 latency above 500ms and connection count high | Add gateway replicas |
| PostgreSQL connections above 80% | Check PgBouncer and connection pooling |
| Redis memory above 80% | Inspect large keys and retention settings |
| Event queue backlog above 1000 for sustained periods | Scale consumers or inspect failures |

## 7. Observability

The observability stack includes Prometheus, Alertmanager, Grafana, Loki, Tempo,
Promtail, and database/cache exporters.

Use application events and response status codes to investigate outbound
HTTP failures. The shared Python logger and worker suppress raw HTTPX
request summaries and transport debug records. See the [HTTP privacy
rules](../architecture/observability-guidelines.md#http-request-privacy).
Review collector and proxy settings independently.

Start it with:

```bash
make monitoring-up
```

Production Python runtimes fail closed unless `OTEL_ENDPOINT` or the standard
`OTEL_EXPORTER_OTLP_ENDPOINT` is set. The production Compose stack defaults
`OTEL_ENDPOINT` to `http://tempo:4317` through
`docker/compose/docker-compose.app.yml`; use an external collector endpoint when
Tempo is not part of the deployment.

Critical signals:

| Signal | Target |
|--------|--------|
| HTTP P99 latency | Below 2s |
| HTTP 5xx rate | Below 1% |
| LLM API error rate | Below 5% |
| Event queue backlog | Below 1000 |
| PostgreSQL connection usage | Below 80% |
| Redis memory usage | Below 80% |

Log expectations:

- Production logs use structured JSON.
- Logs must include `trace_id`, `agent_id`, `run_id`, or `work_item_id` when
  available.
- Logs must never include secrets, full API keys, credentials, or raw prompt
  text containing user-sensitive data.

## 8. Troubleshooting

### Service Unavailable

```bash
make ps
make logs-app
curl -f http://localhost:8080/ready
curl -f http://localhost:8000/health/ready
```

If a service is unhealthy:

1. Check container status and restart count.
2. Read service logs around the failing timestamp.
3. Check database, Redis, NATS, and Milvus readiness.
4. Confirm required environment variables are present.
5. Restart only the failed service when the root cause is isolated.

### High Latency

1. Check API P99 latency in Prometheus/Grafana.
2. Inspect PostgreSQL slow queries and PgBouncer pool usage.
3. Inspect Redis latency and memory.
4. Check LLM gateway retries, fallback, and circuit-breaker state.
5. Scale the bottlenecked service only after confirming the bottleneck.

### PostgreSQL Connection Exhaustion

```sql
select state, count(*) from pg_stat_activity group by state;
select count(*) from pg_stat_activity;
```

Use PgBouncer first. Do not raise PostgreSQL connection limits without checking
application connection ownership.

### Redis Memory Pressure

```bash
redis-cli INFO memory
redis-cli --bigkeys
```

Inspect retention policies before deleting keys. Prefer targeted cleanup over
global flush operations.

### LLM API Failure

1. Check `shared.infra.llm_gateway` logs.
2. Confirm the API key is configured without exposing it in logs.
3. Check model fallback and retry categories.
4. Check budget enforcement state.
5. Check the LiteLLM proxy and active provider status if failures are external.

## 9. Database Schema Operations

Production-like environments must apply Alembic migrations before enabling
agent services. The Alembic chain owns the control-plane ledger, requirement
manager tables, business runtime agent operational tables, user-interaction
gateway tables, sync and analysis capability tables, and self-evolution tables.

```bash
alembic upgrade head
alembic check
```

Development services may call `create_tables()` for local bootstrap when
`APP_ENV=development`. Staging and production services should log
`schema_managed_by_alembic` and fail visibly if a required table is missing.
Do not rely on service startup to create or mutate production schemas.

### 9.0.1 Static type checking

Optional but recommended. Run before merging changes to modules in
the type-check scope:

```bash
pip install -r requirements-dev.txt
make typecheck
```

The active scope is the `files` list in `pyproject.toml`
`[tool.mypy]`. Today it covers `shared/core/request_result.py` and
`shared/core/ids.py`; expanding the list one module at a time is
Stage 5 item 3 per
[`docs/architecture/migration-plan.md`](../architecture/migration-plan.md).
Each new module added to the list MUST pass `make typecheck` locally
before merge.

`requirements-dev.txt` is contributor-only tooling and is not shipped
in production images.

### 9.1 Migration round-trip verification

Use a disposable database for this check. Downgrading to the base revision removes tables.
Before a planned rollback, stop writers and verify the backup and restore procedure.
Keep the complete `migrations/` directory together. Seven shared revisions use [the downgrade guard](../../migrations/downgrade.py).

Run guarded PostgreSQL downgrades in a transaction at `READ COMMITTED`.
Put the target schema first in the search path and set a lock timeout for the maintenance window.
The guard takes exclusive locks on the protected tables before checking for durable data.
A transaction at `REPEATABLE READ` or `SERIALIZABLE` can miss a newly committed row even after acquiring the lock.
The migration refuses those isolation levels. Application transactions keep their configured isolation.

Run the Dev, delivery, retention and native receipt checks online.
The budget hold, Sync target and template name revisions also include their checks in generated PostgreSQL downgrade SQL.
Execute the whole script in one transaction. If a check fails, roll back and reconcile the reported data before retrying.
Keep the ledger until its owner approves a separate retention decision.

On PostgreSQL 18, a local test started a downgrade transaction, read its backend ID and held a concurrent write open.
The writer committed or rolled back after PostgreSQL reported it blocking the downgrade.
At `cff5ccb0`, 14 of 36 runs removed committed data or columns.
All six revisions missed commits at both higher isolation levels.
The native receipt and delivery retention revisions also read before locking at `READ COMMITTED`.

The same six revisions preserved all committed writes after the correction.
At `READ COMMITTED`, each downgrade waited, rejected a commit and allowed a rollback.
At the two higher isolation levels, the guard stopped before acquiring locks.
Retention locks the run table before the tombstone table.
Reversing this order deadlocked both writer outcomes in the two-session test.
The [automated cases](../../tests/integration/test_guarded_downgrades.py) cover the three ledger revisions, two schema controls and concurrent template name writes.
The [SQLite checks](../../tests/unit/test_downgrade_guards.py) use a second connection to verify writer exclusion.

Apply [the template name migration](../../migrations/versions/20261230_control_plane_name_keys.py) before deploying the updated control plane.
Template names still accept at most 256 characters. Case folding can expand a name, so PostgreSQL now stores the full comparison key.
For example, 129 copies of `ß` produce 258 characters. SQLite already stores the full key.
An application rollback can leave the wider column in place.
The PostgreSQL downgrade refuses to narrow the column while any key exceeds 256 characters.
Retain the wider column in that case. Truncating a key could make distinct companies share a name.

Run before tagging a release that touches `migrations/versions/`:

```bash
# Provision a dedicated test database; never point this at production.
TEST_DATABASE_URL="postgresql+asyncpg://wisdoverse_cell:wisdoverse_cell@127.0.0.1:5433/wisdoverse_cell_migration_test" \
  make migration-test
```

Use a single `postgresql+asyncpg` URL with a username, host and disposable database ending in `_test`.
Use letters, digits, underscores or hyphens for the database name. Percent-encode reserved characters in credentials.
The runner rejects empty URLs, query parameters, fragments and multiple hosts.
If you omit `TEST_DATABASE_URL`, it uses the local database shown above.
The suffix cannot verify that a database is disposable. Check the target before running the command.

The runner checks the database name and `public` schema before the first upgrade.
All stages use the same connection. `POSTGRES_*` and `DATABASE_URL` cannot redirect the round trip.
The final insert checks both QA JSONB defaults and rolls back its own row.
The script exits with 1 for target or first upgrade failures, 2 for downgrade, 3 for re-upgrade and 4 for the insert probe.

Dev S4.1's synthetic PostgreSQL 18.6 engineering rehearsal passed. To repeat
it on a disposable PostgreSQL 18 database, use an asyncpg URL and run:

```bash
TEST_DATABASE_URL='postgresql+asyncpg://user:password@127.0.0.1:5433/wisdoverse_cell_migration_test' \
  make migration-rehearse-dev

# Or execute PostgreSQL client tools from the local Postgres 18 container.
TEST_DATABASE_URL='postgresql+asyncpg://user:password@127.0.0.1:5433/wisdoverse_cell_migration_test' \
  POSTGRES_CONTAINER=wisdoverse-cell-postgres make migration-rehearse-dev
```

The command writes `.artifacts/s41-dev-postgresql.json` by default. Set
`DEV_MIGRATION_REHEARSAL_REPORT` to choose a different Make target; direct
Python invocation accepts `--report` or `REHEARSAL_REPORT`. Local PostgreSQL
18 client programs are supported. To use clients from a Docker container, set
`POSTGRES_CONTAINER` or pass `--postgres-container <container>` to direct
Python invocation. The runner passes credentials through environment
variables, bounds connect/SQL/client operations at 10/30/60 seconds and does
not retry. The URL and row data are excluded from the sanitized report.

The runner checks fresh round trips, legacy Dev schema/ownership parity,
stamp rollback/restamp with synthetic task/log/outbox rows, sentinels,
injected transactional failure, actual drift rejection, inherited downgrade
protection, and backup plus complete generated-schema loss and restore with
post-restore schema/data comparison. It removes its UUID-named isolated schema
and verifies cleanup. See the [S4.1 evidence record](../architecture/evidence/dev-migration-s41.md)
and [candidate scope](../architecture/per-runtime-migrations.md#21-dev-s41-engineering-acceptance).

If `schema_cleanup` fails, use the report's exact generated schema identifier.
Before manual removal, confirm the `dev_rehearsal_` prefix, 32 lowercase
hexadecimal suffix, correct disposable database, and no active use. Drop only
that exact schema. Never run broad prefix or public-schema cleanup. The
candidate remains rehearsal-only; production migration ownership stays with
the shared chain until a separate physical cutover is accepted.

`make migration-test` runs `alembic upgrade head`,
`alembic downgrade base`, then `alembic upgrade head` again. A failing
exit code at any step blocks the release per
[`docs/architecture/release-checklist.md`](../architecture/release-checklist.md)
§5 ("Every new Alembic migration runs cleanly and cleanly reverts").

The per-runtime cutover described in
[`docs/architecture/per-runtime-migrations.md`](../architecture/per-runtime-migrations.md)
will replace this single round-trip with per-runtime
`make migrate-<runtime>` targets.

### 9.2 Run evidence indexes

Revision `20261226_run_evidence_indexes` builds three partial indexes in
one transaction. On PostgreSQL, the builds block writers until commit.
Dropping the indexes can block readers too.

1. Rehearse the upgrade and downgrade on a representative backup.
2. Check free space and long-running transactions.
3. Drain writers during a maintenance window.
4. Set session lock and statement timeouts for the approved window.
5. Apply the migration through the existing Alembic job.
6. Check the revision and all three [index definitions](../../migrations/versions/20261226_run_evidence_indexes.py).
7. Verify a run with known approvals, charges and audit events before resuming traffic.

After an error, check the active revision and index names before retrying.
An interrupted upgrade should leave the previous revision intact.
Resolve any conflicting index through the database owner.
The immediate predecessor is `20261225_sync_projection_target`.
The downgrade removes the three indexes and keeps the evidence rows.

## 10. Control Plane Operations

The control-plane ledger is opt-in until migrations are applied and the operator
API is ready for the target environment.

```bash
CONTROL_PLANE_ENABLED=true
CONTROL_PLANE_COMPANY_ID=cmp_wisdoverse_cell
CONTROL_PLANE_APPROVAL_ENFORCED=true
CONTROL_PLANE_LLM_BUDGET_ENFORCED=true
CONTROL_PLANE_TOOL_BUDGET_ENFORCED=true
CONTROL_PLANE_LOCAL_ADAPTER_ENABLED=false
CONTROL_PLANE_LOCAL_ADAPTER_ALLOWLIST=
CONTROL_PLANE_HTTP_ADAPTER_ALLOWLIST=
CONTROL_PLANE_OPERATORS_JSON=<server-only-json-with-token-sha256-and-scopes>
```

Production policy:

- Keep `CONTROL_PLANE_LOCAL_ADAPTER_ENABLED=false`.
- Use the `http` adapter to call deployed `create_agent_app()` services.
- Require `X-Internal-Key` for control-plane service routes.
- Configure `CONTROL_PLANE_OPERATORS_JSON` with token hashes, actor IDs,
  company scopes, action scopes, and role IDs where needed. Never put raw
  operator tokens in this JSON. Staging/production fails closed with a 503 if
  operator authentication is not configured; caller-supplied `actor_id` is
  never an identity claim.
- Keep `CONTROL_PLANE_HTTP_ADAPTER_ALLOWLIST` empty until explicit outbound
  destinations have been reviewed and allowlisted.
- Record run, approval, artifact, budget, and audit evidence on the same trace.
- Fail closed when an adapter is missing or not allowlisted.

Task execution path:

```text
operator -> POST /api/v1/control-plane/work-items/{work_item_id}/run
         -> owner AgentRole resolved
         -> AgentRun created
         -> adapter resolved
         -> POST /agent/request on deployed service
         -> output, errors, budget usage and evidence recorded
         -> successful work waits for review in blocked status
         -> operator accepts the evidence and closes the work
```

Use the work-item command to keep task state, run evidence and timeline records together.
Internal services can also call `POST /api/v1/control-plane/agents/{agent_id}/wake`.
When the wakeup claims a work item, success leaves it `blocked` for review.
A confirmed failure leaves it `failed`. Cancellation leaves it `cancelled`.
If the executor outcome is unknown, reconcile the execution before retrying.
A lost wakeup response does not authorize another run. Check the work item and its activity first.
For a [keyed manual wakeup](api-reference.md#retry-a-manual-wakeup), keep the original request and key.
After human approval, send that same request again to start the approved execution.
Do not assume the browser buttons or older servers preserve a key.

For a manual wakeup, supply the work item's `goal_id` to link the run to that goal.
If you omit `goal_id` or send null, the run keeps its work item link and has no goal.
If the supplied goal conflicts with the work item's goal, the service returns HTTP 400 `link_mismatch`.
Check the work item before retrying. The denial creates no approval, execution or charge.

Task operation path:

```text
operator -> GET /api/v1/control-plane/work-items/{work_item_id}/activity
         -> inspect runs, artifacts, decisions, approvals, and audit evidence
operator -> POST /api/v1/control-plane/work-items/{work_item_id}/retry
operator -> POST /api/v1/control-plane/work-items/{work_item_id}/reassign
operator -> POST /api/v1/control-plane/work-items/{work_item_id}/block
operator -> POST /api/v1/control-plane/work-items/{work_item_id}/close
```

Heartbeat path:

```text
scheduler -> POST /api/v1/control-plane/scheduler/heartbeats/run-once
          -> due active AgentRole records selected
          -> one AgentRun per due wakeup
          -> evidence appended to timeline
```

Budget policy:

- `LLMGateway` uses provider token counts and a local price estimate.
  Models without a matching rate use the Claude Sonnet estimate.
- `CONTROL_PLANE_TOOL_BUDGET_ENFORCED=true` covers registered tool handlers with a positive `estimated_cost_usd`.
  Direct handlers outside the registry require their own admission checks.
- [Investigate open attempts](../runbooks/product-governance.md#investigate-and-reconcile) before repeating an uncertain operation.
- When budget enforcement is enabled, `BudgetGuard` must approve the estimated
  cost before the call runs.
- A call with a matching budget policy retries only the approved model.
  An overload can exhaust retries even if the policy lists another model.
  Frozen skill selections also keep their model.
- Without a matching policy or frozen selection, overload recovery can still switch models.
  `create_messages` checks the alternate model against the original request cap before dispatch.
  That check uses the same input estimate and output token limit.
- Reconcile provider charges separately. Missing usage and failed attempts can leave local totals incomplete.

Approval policy:

- Finance, legal, customer-impacting, and technical high-risk actions require
  human approval.
- `ToolRegistry` blocks `is_destructive` or `requires_approval` tools before
  the handler runs when `CONTROL_PLANE_APPROVAL_ENFORCED=true` unless the tool
  context carries an already approved `approval_id`.
- Gateway-local tools that are not executed through `ToolRegistry` must enforce
  the same contract through an injected approval port. For example, Feishu
  Bitable schema mutations require an approved control-plane approval id before
  `create_field` runs.
- Approval resolution must be append-only and visible in the control-plane
  timeline.

EventBus failure visibility:

- Runtime outbox dispatch exposes
  `wisdoverse-cell_outbox_pending_oldest_age_seconds` by runtime so operators
  can alert on the oldest unsent integration event before consumers go stale.
  Prometheus rules `OutboxBacklogAgeWarning` and
  `OutboxBacklogAgeCritical` are defined in
  `docker/prometheus/rules/application.yml`.
- Redis EventBus exposes `get_pending_count(event_type, group)` for consumer lag.
- Redis EventBus writes failed handler events and malformed payloads to
  `dlq.failed`; operators can inspect it with `get_dead_letter_count()` and
  `list_dead_letters()`. Malformed-payload DLQ records store payload length and
  a SHA-256 fingerprint instead of raw event content. Prometheus exports
  `wisdoverse-cell_eventbus_dlq_messages_total`,
  `wisdoverse-cell_eventbus_dlq_length`, and
  `wisdoverse-cell_eventbus_queue_length_by_type`. Prometheus rules
  `EventBusDLQGrowth` and `EventBusDLQNotEmpty` are defined in
  `docker/prometheus/rules/application.yml`.
- NATS deployments use JetStream redelivery and consumer stats instead of the
  Redis DLQ stream. Malformed NATS payload logs include payload length and a
  SHA-256 fingerprint, not raw event content.

### 10.1 Scheduler Worker Profile

The worker calls `POST /api/v1/control-plane/scheduler/heartbeats/run-once` over HTTP. The Control Plane owns the database claims and reservations.

Start the bundled topology first. The worker Compose file attaches to the existing backend network as a separate project invocation.
Use the same project name as the running topology. The bundled API listens at `http://cell:8000`.
Set `CONTROL_PLANE_BASE_URL=http://ai-core:8000` for split agents.

An interrupted first PostgreSQL startup can leave the per-agent roles missing.
Run `make db-bootstrap` with the deployment's existing database credentials to finish initialization on its volume.

Set `CONTROL_PLANE_WORKER_OPERATOR_TOKEN` to a server-issued token.
Grant its SHA-256 hash the worker's company and the `work:execute` scope in `CONTROL_PLANE_OPERATORS_JSON`.
The worker also sends `CONTROL_PLANE_WORKER_INTERNAL_KEY`, which defaults to the server's `INTERNAL_SERVICE_KEY` in Compose.
Both `cell` and `ai-core` receive the server key and operator grants.
Set the same `PM_API_KEY` on the worker when the API requires its `X-API-Key` header.

Run the following command from the repository root. Set the replica count to one for a single poller.

```bash
docker compose --env-file .env --project-name wisdoverse-cell \
  -f docker/compose/docker-compose.control-plane-worker.yml \
  --profile control-plane-worker up -d --scale control-plane-worker=2
```

Check each worker's health with the same project and Compose file.

```bash
docker compose --env-file .env --project-name wisdoverse-cell \
  -f docker/compose/docker-compose.control-plane-worker.yml \
  --profile control-plane-worker ps control-plane-worker
```

Polling retries use the existing execution claims. Uncertain executor effects require operator reconciliation.

### 10.2 Operating Metrics and Alerts

The Control Plane exposes authenticated, company-scoped
`GET /api/v1/control-plane/operating-metrics` JSON and
`GET /api/v1/control-plane/operating-metrics/prometheus` text endpoints; both
require `control-plane:read`. The Prometheus alert rules in
`docker/prometheus/rules/control-plane-alerts.yml` cover old pending approvals,
execution recovery backlog, old outbox backlog, adapter errors, queue delay,
run success rate, and accepted-outcome cost. The assigned owner is the
**platform** team. Review every alert's runbook and threshold before enabling
it in a deployment. Export only low-cardinality aggregate metrics: company,
user, run, and approval IDs must not become Prometheus labels. This rule file
is an implementation surface, not proof that an alerting deployment is active.

### 10.3 Governed Skill Execution and Recovery

Skill execution instrumentation remains opt-in:

```bash
EVOLUTION_SKILL_EXECUTION_ENABLED=false
```

Keep it disabled until a deployment owner has reviewed the target runtime,
signing-key distribution, provider policy, budgets, evaluation cases and
rollback path. When enabled on a traced task, the LLM gateway requests a frozen
selection from the Evolution service's internal-key-protected
`POST /api/v1/evolution/skill-executions/resolve` endpoint. It maps the skill
as `agent_id:task_type.replace("_", "-")`. The returned versioned prompt,
model and supported generation parameters are configuration-hash-bound and
HMAC-signed; resolution happens before budget estimation/reservation and
provider dispatch. A selected frozen skill disables model fallback for that
request. If no governed route is found, ordinary execution continues without
a governed selection and no live canary score is recorded.

After execution, a task-local trace records the skill ID and actual selected
version. The Evolution owner records an evaluator score (or the existing
success/failure fallback score) through
`POST /api/v1/evolution/skill-executions/results`; owner-database checks
deduplicate repeated observations for the same trace/version. This records
instrumentation behavior only. Live provider observations and a validated
model/provider/platform pilot remain pending.

For a pending Control Plane release, `/release/reconcile` only looks up and
records an existing native acknowledgement. It does not send another command.
Use the explicit `/release/recover` operation only when the original command
has expired and the native receiver returns authoritative `404`. If lookup
finds the prior acknowledgement, persist that acknowledgement instead of
replacing the command. Transport failure, timeout, 5xx, or any unknown result
must leave the command pending for later reconciliation; it is not evidence
that the receiver did not apply it. Recovery checks immutable command ID and
payload hash ownership and requires a fresh valid snapshot-bound approval for
non-shadow transitions before issuing a replacement.

#### Automatic optimization

`EVOLUTION_AUTO_OPTIMIZE` defaults to `false`.
The runtime shares skills and experiments within one deployment.
Set `CONTROL_PLANE_COMPANY_ID` to the company that owns those resources.

The runtime checks `payload.company_id` and `payload.metadata.company_id`.
Every supplied ID must exactly match the owner. An invalid metadata object also excludes the event.
If recording is enabled, the active run must belong to that company and agent.
A failed recording cannot borrow an outer run. Standalone agents can use the configured company.
The runtime adds missing ownership to the private trace copy. The original event stays unchanged.
Trace storage requires valid ownership even when automatic optimization is disabled.
Excluded events still reach the agent and retain the existing skill execution reporting path.

Only completed successes and failures with valid ownership advance the reflection counter.
Cancelling the foreground handler leaves the counter unchanged and cannot start a new reflection.
The optimizer filters the recent window before reflection.
It excludes legacy rows without explicit ownership and skips empty results.
Older rows outside the window do not replace discarded rows.

### 10.4 Operator Workbench Ingress

Set `NEXTAUTH_URL` to the public workbench origin. Leave it empty to use
`http://localhost` with `HTTP_PORT` in local Compose.
Terminate TLS at the reverse proxy in front of the workbench's `web` entry point.
The split deployment's `GATEWAY_HOST` is the Rust gateway origin.

Set `CONTROL_PLANE_OPERATOR_TOKEN` for the web server. Put its SHA-256 hash
and required company and action scopes in `CONTROL_PLANE_OPERATORS_JSON` on
the Control Plane API. Set `INTERNAL_SERVICE_KEY` on the API. The web server's
`CONTROL_PLANE_INTERNAL_KEY` defaults to that key. Leave
`CONTROL_PLANE_API_BASE_URL` empty to use `http://cell:8000/api/v1` in bundled
Compose or `http://ai-core:8000/api/v1` in split Compose.

Set the same private `PM_API_KEY` for the API and the web server in production.
Compose passes it to both services. The operator proxy forwards it to the
configured API. Development without an API key keeps the existing behavior.

Before signing in, confirm that `/api/auth/session` returns 200 and
`/api/operator/control-plane/work-items` returns 401 on the workbench origin.
Sign in as an administrator and open `/en/workflows`. Check the work-item
list for the configured company.

To disable the proxy, clear `CONTROL_PLANE_OPERATOR_TOKEN` and recreate the web
service. Authenticated proxy calls then return 503. To roll back the route,
restore the previous Compose files and recreate the web service and API owner.

## 11. Local E2E Verification

Use real browser E2E after Docker, routing, authentication, or frontend route
changes. The frontend Playwright suite enables local development credentials
only through explicit environment variables.

Minimal browser run:

```bash
cd frontend
npm run test:e2e
```

Full-stack browser run against a live backend:

```bash
cd frontend
NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:8000/api/v1 \
E2E_BACKEND_HEALTH_URL=http://127.0.0.1:8000/health \
npm run test:e2e
```

Playwright starts an isolated Next.js server on `127.0.0.1:3100` by default
with dev auth enabled. Use `PLAYWRIGHT_PORT=<port>` for a different isolated
port. When the frontend server is already running and has the correct auth
environment, use `PLAYWRIGHT_BASE_URL=<url>` to reuse it instead of starting a
second dev server.

## 12. Command Reference

```bash
make up-dev
make down-dev
make up
make down
make up-prod
make down-prod
make up-infra
make down-infra
make restart
make logs
make logs-app
make logs-obs
make ps
make build
make build-no-cache
make test
make test-public
make test-unit
make test-integration
make docker-test
make load-smoke
make clean
make proto
make proto-python
```

Update this guide whenever Compose layers, runtime switches, ports, health
checks, alert rules, or operational procedures change.
