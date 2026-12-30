# Frontend browser checks

`control-plane-workflow.spec.ts` exercises the Workflow Desk through visible
operator controls while Playwright intercepts the control-plane HTTP routes.
These cases check the browser/API contract and state rendering for work
creation, reassignment, execution denial, failure/retry, approval decisions,
execution-key reuse, artifact review, and closure. The mock does not verify
backend persistence, runtime delivery, QA behavior, or restart recovery; it is
not roadmap acceptance for a live business flow.

Run the mocked browser cases from `frontend/` with:

```bash
npm run test:e2e -- e2e/control-plane-workflow.spec.ts
```

`live-cell-home.spec.ts` is an opt-in, read-only check against an existing
deployment. `live-stack.spec.ts` checks only a configured backend health URL.
Neither spec creates work or validates the full operator lifecycle.

`control-plane-real-api.spec.ts` is an opt-in operator recovery acceptance
case. The operator requires approval when creating work.
The first approved subprocess fails. Reassignment and retry require a separate approval.
Neither approval launches work. The operator resubmits each approved request through **Run work**.
The test links both decisions to their audit entries, execution keys, runs and budget charges.
The failed artifact remains visible without review controls.
The test checks the synthetic period, five metrics, artifact ID and hash.
It rejects the successful output, reloads the review, accepts the output and closes the work.
It uses the displayed artifact ID to create a knowledge reference in the company panel.
It selects a reader from the company role list and checks the requested and stored role IDs.
It checks that Escape moves focus to the retention field without changing those IDs.
It reads the reference and repeats deletion review after a competing access change.
Its browser requests pass
through the authenticated Next.js operator proxy to a separately prepared,
isolated Control Plane and PostgreSQL fixture. Start that backend and the Next
server with `CONTROL_PLANE_API_BASE_URL`, `CONTROL_PLANE_OPERATOR_TOKEN`,
`CONTROL_PLANE_INTERNAL_KEY`, and `PM_API_KEY` configured for the test fixture.
Run the browser test:

```bash
REAL_CONTROL_PLANE_E2E=1 \
PLAYWRIGHT_BASE_URL=http://localhost:3200 \
PLAYWRIGHT_SKIP_WEB_SERVER=1 \
npm run test:e2e -- e2e/control-plane-real-api.spec.ts
```

Start the isolated API fixture on port 8101 from the repository root.

```bash
TEST_DATABASE_URL=<disposable-postgres-url> PM_API_KEY=synthetic-browser-api-key \
  PYTHONPATH=. python scripts/roadmap_acceptance_server.py
```

The API drops its fresh schema on graceful shutdown. It enforces the test API
key, internal key `synthetic-browser-internal`, and operator token
`synthetic-browser-operator`. Configure the Next proxy with those values.
Set `CONTROL_PLANE_API_BASE_URL=http://127.0.0.1:8101/api/v1`,
`AUTH_SECRET=<synthetic-local-secret>`, and `NEXTAUTH_URL=http://localhost:3200`.
Start Next with `npm run dev -- --hostname localhost --port 3200`.
The CI frontend job provisions PostgreSQL and runs both the seven mocked cases
and this one real case; its JUnit gate rejects skips or missing collection.

The browser's configured base URL should match the origin used to start Next;
the spec supplies that same `Origin` header for writes because the operator
proxy enforces an exact same-origin check. In this local fixture, use
`http://localhost:3200` for both. The spec defaults to the
`cmp_roadmap_browser` company, `g_browser` goal, and
`dev-browser` report executor and `dev-browser-fail` failing executor.
`REAL_CONTROL_PLANE_COMPANY_ID`, `REAL_CONTROL_PLANE_GOAL_ID`,
`REAL_CONTROL_PLANE_AGENT_ID`, and `REAL_CONTROL_PLANE_FAILING_AGENT_ID` can
override those identifiers. Use a disposable isolated database. The test
verifies both run IDs, the successful artifact and cost, the close gate,
and both review hashes after browser reload. Provider-platform, QA-agent,
backend restart and staging acceptance remain separate checks.

## Measure operator outcomes

Use [the five-case benchmark](control-plane-operator-mix.spec.ts) with a fresh, isolated copy of the real API fixture above.
Keep its default company, goal and agent IDs.
Use a production build of the console.
Run this benchmark separately from the other browser checks.
The cases create work, resolve approvals and spend synthetic budget.

### Run and verify a local batch

Use a POSIX host, a clean checkout with the [development dependencies](../../docs/overview/onboarding.md) and a disposable PostgreSQL database.
Set `TEST_DATABASE_URL` to its `postgresql+asyncpg://` URL.
Use a database role that can create and drop schemas.
Run these commands from the repository root.

```bash
(
  set -e
  cd frontend
  npm ci
  npx playwright install chromium
  npm run build
  cp -R .next/static .next/standalone/.next/
  cp -R public .next/standalone/
  cd ..
  python -m scripts.measure_operator_mix --size tiny --smoke
  python -m scripts.measure_operator_mix --size wide --smoke
)
```

The [runner](../../scripts/measure_operator_mix.py) starts the API and the standalone console on loopback.
It uses synthetic credentials, a temporary admin store and a fresh schema per batch.
The tiny list starts with one goal and no work.
The wide list adds 99 active goals and 100 queued items before the first case.
The browser checks both visible lists before each wide case.

Omit `--smoke` for six measured rounds.
The runner emits JSON lines only after the browser passes, the database checks succeed and the fixture drops its schema.
It counts executor launches and starts, then checks each acceptance and refusal in a fresh session.
It checks all rounds, including warmup.
If cleanup fails or the host stops, discard the disposable database before the next batch.
Keep Python assertions enabled.
Use the same build and runner for every batch of one revision.

### Run the browser check against a prepared fixture

Start both services separately for this command.
This path checks browser responses only.
For a prepared wide fixture, add `REAL_OPERATOR_MIX_WIDE=1`.

```bash
REAL_OPERATOR_MIX_E2E=1 \
PLAYWRIGHT_BASE_URL=http://localhost:3200 \
PLAYWRIGHT_SKIP_WEB_SERVER=1 \
npm run test:e2e -- e2e/control-plane-operator-mix.spec.ts --project=chromium --workers=1 --retries=0 --reporter=line
```

Each round covers acceptance, a lost reply and replay, a rejected approval, a budget refusal and a company scope refusal.
Only the lost reply case intercepts a request.
It reads the successful upstream response before simulating a browser timeout.
The operator resends the original request.

The first round warms up the services.
Six measured rounds emit 30 JSON records and one summary.
Set `REAL_OPERATOR_MIX_SMOKE=1` for one measured round.
If any batch fails, retain the failure record and stop the comparison.
See the [paired browser results](../../docs/evidence/operator-mix.md) for the timing boundaries and the independent checks.
