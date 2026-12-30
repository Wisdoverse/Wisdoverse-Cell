# Wisdoverse Cell Frontend

This package is the Next.js operator console for Wisdoverse Cell. It renders the
control-plane workbench, evolution proposals, agent fleet, approvals,
requirements, activity, and monitoring surfaces used by operators.

The product contract lives at the repository root. Read these before changing a
cross-boundary workflow:

- [`../SPEC.md`](../SPEC.md)
- [`../docs/INDEX.md`](../docs/INDEX.md)
- [`../docs/overview/architecture.md`](../docs/overview/architecture.md)
- [`../docs/overview/project-layout.md`](../docs/overview/project-layout.md)
- [`../docs/guides/api-reference.md`](../docs/guides/api-reference.md)

## Stack

- Next.js 16 App Router, React 19, and TypeScript
- Tailwind CSS 4 with Radix/shadcn-compatible UI primitives
- `next-intl` for locale routing and messages
- `next-auth` for authentication integration
- SWR, TanStack Table, Recharts, Zod, Sentry, and OpenTelemetry
- Vitest, Testing Library, and Playwright

## Quick Start

From the repository root:

```bash
make frontend-dev
```

From this package:

```bash
npm ci
npm run dev
```

Open `http://localhost:3000`. Pages that call backend APIs require the
corresponding backend services, gateway routes, and environment variables from
the repository root `.env.example`.

## Commands

| Command | Purpose |
|---------|---------|
| `npm run dev` | Start the local Next.js dev server |
| `npm run build` | Build the standalone production artifact |
| `npm run start` | Serve the built production artifact |
| `npm run lint` | Run ESLint and FSD boundary checks |
| `npm run lint:fsd` | Check Feature-Sliced Design layer and public API boundaries |
| `npm run test` | Run Vitest once |
| `npm run test:watch` | Run Vitest in watch mode |
| `npm run test:e2e` | Run Playwright end-to-end tests |
| `make frontend-dev` | Root-level wrapper for `npm run dev` |
| `make frontend-build` | Root-level wrapper for `npm run build` |
| `make frontend-lint` | Root-level wrapper for `npm run lint` |
| `make frontend-test` | Root-level wrapper for `npm test` |

## Source Layout

```text
frontend/
|-- src/app/          # App Router layouts, routes, route handlers, and CSS entry
|-- src/entities/     # Domain data, API hooks, models, and entity UI
|-- src/features/     # User actions and intent-level UI flows
|-- src/widgets/      # Composed operator surfaces assembled from slices
|-- src/shared/       # Business-neutral UI primitives, providers, and foundations
|-- src/lib/          # API transport, auth, telemetry, registries, and neutral utilities
|-- src/i18n/         # Locale routing and request configuration
|-- src/messages/     # Locale message catalogs
|-- src/test/         # Test setup and shared test utilities
`-- e2e/              # Playwright scenarios
```

## Architecture Rules

The frontend follows strict Feature-Sliced Design.

- Route files in `src/app/` stay thin. They compose widgets and pass route or
  search parameters; they do not own control-plane state.
- Domain data, API hooks, and entity-level presentation live in
  `src/entities/<domain>/`.
- User actions live in `src/features/<action>/`.
- Full operator surfaces live in `src/widgets/<surface>/`.
- Business-neutral UI primitives, providers, and UI-only hooks live in
  `src/shared/`.
- The [metric cards](src/shared/ui/metric-summary.tsx) share layout and colors across Activity, Agents, Questions and Messages.
  Each widget calculates its own values and supplies translated labels and descriptions.
- `src/components/` is retired. Do not add files there.
- `src/hooks/`, `src/lib/hooks/`, and `src/lib/registry/` are retired. New code
  imports canonical shared UI hooks from `src/shared/` and domain hooks or
  registry data through each slice public API.
- Frontend code calls documented HTTP/API contracts and typed hooks. It must not
  import backend, agent, adapter, database, or LLM implementation modules.
- Use the canonical runtime identifiers exactly: `wisdoverse-cell` (kebab),
  `wisdoverse_cell` (snake), and the existing agent IDs.
- Project language is English for docs, code comments, API descriptions, and
  internal prompts. Locale files and intentional user-facing copy may use other
  languages.

Recommended dependency direction:

```text
src/app -> src/widgets -> src/features -> src/entities -> src/shared and src/lib
```

`entities` must not import from `features` or `widgets`. `features` should not
own long-lived domain state. `widgets` may compose slices, but should avoid
duplicating API clients or registry data already owned by entities.
Use the public API when importing from a lower layer, for example `@/entities/agent`.
Features and widgets cannot import sibling slices. Entities can expose a narrow entry point for another entity.
For example, the activity entity imports agent display components through `@/entities/agent/@x/activity`.
Keep each entry point specific to its consumer.
The [FSD checker](scripts/check-fsd-boundaries.mjs) checks literal module paths in declarations, re-exports, dynamic imports and import types.
For dynamic imports, it also checks literals inside parentheses, type assertions, `satisfies` expressions and non-null assertions.
It skips test files, direct `require()` calls and computed paths. The [boundary tests](src/test/fsd-boundaries.test.ts) exercise allowed and forbidden imports.

## Working on a Slice

1. Put backend contract usage in an entity API module or hook.
2. Put operator actions in a feature package.
3. Put page-level composition in a widget package.
4. Keep route files to layout, metadata, params, and widget composition.
5. Place tests beside the slice they protect.
6. Update the API docs or event catalog when a cross-boundary contract changes.

The `agent-definition` feature shares form fields across the create and edit dialogs.
The create dialog offers role templates and an editable ID.
The [draft tests](src/features/agent-definition/ui/agent-create-dialog.test.tsx) cover automatic and custom IDs.
Canceling or failing to save preserves the draft within the session. A successful save clears it.
The edit dialog checks the definition version on save and can reload after a conflict.

## Testing and Quality Gates

ESLint 10 uses the official `@eslint/compat` adapter for older Next.js plugins.
Three package overrides use the same ESLint version for React, import, and accessibility plugins.
Their peer declarations do not yet include ESLint 10.
`npm run lint` checks invalid examples to confirm that seven rules report invalid code.
Remove the adapter and overrides after all three plugins declare ESLint 10 in their peer dependencies.
Run the full frontend checks after each change.

After `npm ci`, run `npm test -- src/test/dependency-overrides.test.ts src/test/sentry-sourcemaps.test.ts` to check package overrides.
The tests compare both root dependency lists and check each scoped override against the locked parent's dependencies or peers.
The Sentry test follows Next.js to its installed plugin and checks the glob version and matching files.
When updating Sentry, check this path even if the old plugin still appears at the lockfile root.
After a minimatch update, run `npm ls minimatch` to check each nested copy.
ESLint can resolve a different copy under `@eslint/config-array`.

The locked OpenTelemetry Node SDK requires `@opentelemetry/api` below 1.10.0 and `@opentelemetry/resources` at 2.11.0.
Review both constraints with `npm ls @opentelemetry/api @opentelemetry/resources` when updating the SDK.
Run `npx playwright install chromium` after a Playwright update to install the matching browser.

Use the narrowest useful check while iterating, then run the broader gates before
handing off frontend changes.

```bash
npm run test -- --run <path-or-pattern>
npm run lint
npm run test
npm run build
```

Run Playwright when changing navigation, authentication, route behavior,
operator workflows, or browser-only integrations:

```bash
npm run test:e2e
```

For a local full-stack E2E run, point the browser tests at the live backend and
keep the frontend dev server explicit:

```bash
NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:8000/api/v1 \
E2E_BACKEND_HEALTH_URL=http://127.0.0.1:8000/health \
npm run test:e2e
```

### Navigation and review

The [home checks](src/widgets/home/ui/command-center.test.tsx) cover the page heading and links while data loads.
The server renders the localized home title. The browser then selects a greeting using local time.
The command center waits for all four reads before it shows metrics or recommends an action.
If a read fails, navigation stays available and the data area shows an error.

**Pending Approvals** counts requests. One work item can have several requests.
If work still awaits approval after the inbox clears, check the workflow desk for the latest decision.
**Need Attention** adds open work items and pending requests from the loaded lists.
For approvals, `200+` means another page is available. An older server that returns a full page
without pagination information shows `≥200`. The same limit applies to the requests in **Need Attention**.

The [focus tests](e2e/focus.spec.ts) exercise mobile navigation and keyboard dismissal.
Selecting a destination closes the mobile sidebar, including the current destination.
Escape returns focus to the sidebar toggle.
Canceling the requirement confirmation dialog returns focus to the original action when it remains available.
The [pagination tests](src/shared/ui/data-table.test.tsx) select the previous and next buttons by their accessible names.
Both names and the item count follow the active locale. A disabled button cannot request another page.

The [approval inbox](src/widgets/approvals/ui/approvals-page-widget.tsx) shows up to 200 pending requests per page.
Use **Older requests** to continue or **Latest requests** to return to the start.
Counts and category filters cover the current page. An empty category can have matches on another page.
The inbox keeps your filter as you move between pages.
Each visit loads a fresh page before you can approve or reject a request.
It pauses navigation while a decision and its refresh finish.
Servers without approval pagination show only the first page.

After you approve a work item run, **View work item** opens that request in Workflow Desk.
Each confirmed decision keeps its own link until you leave the inbox page.
The link contains the goal, work item and approval IDs. It carries no execution key or input.
When either list omits the requested record, Workflow Desk reads it by ID and checks its company and goal.
The link can add one entry to each list of 100 recent records.
Before you select **Run work**, [check the approval and execution history](../docs/runbooks/product-governance.md).

The [requirement checks](e2e/requirements.spec.ts) verify the dashboard link and the first filtered request.
The list accepts a single `pending`, `confirmed` or `rejected` status and ignores unknown or repeated values.
Clearing the filter removes it from the URL.
The tests cover all 21 lists of up to two values drawn from the three recognized statuses and one unknown value.
Manual replies use the same `user` source label as individual review decisions.
This label grants no permissions and cannot identify the operator.

Run the navigation and runtime checks locally.

```bash
npm run test:e2e -- e2e/focus.spec.ts e2e/agents.spec.ts e2e/home-runtime-status.spec.ts e2e/requirements.spec.ts
```

CI runs the mocked operator checks on the standalone build.
The [runtime scenarios](e2e/home-runtime-status.spec.ts) exercise idle and running agents through the operator proxy.
The separate PostgreSQL scenarios still verify real approvals and persisted outcomes.

### Agent roles

The [role catalog](src/entities/agent/model/registry.ts) supplies both agent dialogs.
Each dialog uses localized role and domain labels. The API receives stable IDs.
Selecting a role suggests its domain and a title. A custom title survives a role change.
In the editor, typing a custom ID such as `qa-lead` keeps the input open when the text reaches `qa`.
Choosing a catalog entry switches back to that role.

The [create tests](src/features/agent-definition/ui/agent-create-dialog.test.tsx) check how labeled fields map to the submitted definition.
The [edit tests](src/features/agent-definition/ui/agent-edit-dialog.test.tsx) check that subscriptions and published events stay separate when you save.
The [configuration tests](src/widgets/agent-detail/ui/agent-config.test.tsx) cover empty lists, translated labels and unfamiliar identifiers.
The [catalog test](src/entities/agent/model/registry.test.ts) checks each registered role against the available choices.

Switching between process and HTTP clears adapter fields and keeps the current cost and heartbeat settings.
Switching back restores the saved adapter configuration. A field cleared after that stays out of the update.
These checks cover the edit request. They do not run the adapter.

### Knowledge review

The company panel loads reader roles on request through the existing agent list.
The selected company scopes each request.
The editable list of role IDs preserves grants outside the returned page.
Changing company clears both the draft and the choices.

The [real API case](e2e/control-plane-real-api.spec.ts) checks deletion after a concurrent access revision.
The owner reviews the latest version before retrying.
The [company panel tests](src/widgets/company-governance/ui/company-governance-page.test.tsx) cover company changes, pending reads and original retention timestamps.

```bash
TZ=Europe/Berlin npm test -- company-governance --maxWorkers=1
TZ=UTC npm test -- company-governance --maxWorkers=1
```

### Batch review

Select rows on one page and review the titles and IDs before submitting.
Changing the search, filters or page clears the selection.
Rejection requires a reason.
Each submission sends one request with the selected requirement IDs and the `user` source label.
The API can apply only some decisions.
The client checks each result ID and the totals before reporting success.
If the result is unknown, check the current statuses before retrying.

### Native intake browser fixture

Set `TEST_DATABASE_URL` to a disposable PostgreSQL database using
`postgresql+asyncpg://`, and `TEST_REDIS_URL` to a disposable Redis instance.
Run the fixture with Ruff on `PATH` for the QA subprocess. It starts the
Control Plane, Requirement Manager, PJM, Dev and QA owners with loopback
provider fixtures. Each run creates a temporary database schema and Redis
prefix and removes them on Ctrl-C or SIGTERM.

```bash
python -m scripts.native_intake_browser_fixture --port 8102
```

In a second terminal, start Next.js with the fixture's server-side credentials.
The fixture binds to loopback. These values apply only to this synthetic case.

```bash
cd frontend
AUTH_SECRET=synthetic-browser-auth-secret \
NEXTAUTH_URL=http://localhost:3200 \
CONTROL_PLANE_API_BASE_URL=http://127.0.0.1:8102/api/v1 \
CONTROL_PLANE_OPERATOR_TOKEN=synthetic-delivery-operator-token \
CONTROL_PLANE_INTERNAL_KEY=synthetic-internal-key \
PM_API_KEY=synthetic-pm-key \
WEBUI_ADMIN_STORE_PATH="$(mktemp -d)/admin.json" \
npm run dev -- --hostname localhost --port 3200
```

Run the test from a third terminal after Next.js is ready.

```bash
cd frontend
E2E_NATIVE_INTAKE_REAL=1 PLAYWRIGHT_BASE_URL=http://localhost:3200 \
PLAYWRIGHT_SKIP_WEB_SERVER=1 npm run test:e2e -- e2e/native-requirement-intake-real-api.spec.ts
```

Playwright starts its own Next.js server on `127.0.0.1:3100` by default so
local development servers on port 3000 cannot leak stale environment variables
into E2E runs. Use `PLAYWRIGHT_PORT=<port>` for a different isolated port, or
`PLAYWRIGHT_BASE_URL=<url>` when intentionally reusing an external server.

In browser tests, find **Owner agent** inside the **New Work** or **Edit Work** dialog by name.
Both fields can remain in the page while the first dialog closes.

For UI changes, verify desktop and mobile layouts, text wrapping, loading
states, error states, and empty states. Keep route-level experiences dense and
operator-focused rather than marketing-oriented.

## Creating goals, work and budgets in Workflow Desk

The [creation dialogs](src/widgets/control-plane-workbench/ui/control-plane-workbench-page.tsx) keep separate drafts while the page stays open.
Closing a dialog before submission preserves its draft. A successful creation restores its defaults.
Selecting a different goal clears the work draft.
If a goal or work request lacks confirmation, closing the dialog discards that draft.
[Check the result](../docs/runbooks/product-governance.md#confirm-a-new-goal-or-work-item) before you submit another request.
Select a goal before you create work.
If **Require human approval for all executions** stays unchecked, the form omits `approval_required`.

Choose a budget scope and period when you create a policy.
Editing the policy leaves both unchanged.
The budget editor sends only the fields you change.
For example, a limit change leaves a paused policy paused.
A refresh updates untouched fields and preserves your edits.
The editor accepts fractional dollar limits and warning thresholds such as 0.835.
While saving an existing policy, the editor locks its inputs and stays open.
If the service rejects the update, the editor keeps your draft.
A successful update can close the editor even when the next refresh fails.
If you see a loading error or lose the response, refresh and check the stored policy before trying again.
Closing the editor discards unsaved changes to an existing policy.

If two operators change the same field, the last successful write sets its value.
Check that field again before you save.

## Execution recovery in Workflow Desk

The [operating metrics panel](src/widgets/control-plane-workbench/ui/operating-metrics-panel.tsx) hides the cards and recovery controls if a refresh fails or the response belongs to a different selected company.
Without a selected company, the server resolves the company.
Terminal run success and work acceptance use different denominators. Both display `<0.1%` or `>99.9%` near the endpoints.
Only exact zero and one appear as `0%` and `100%`.

The [recovery panel](src/features/execution-controls/ui/execution-recovery-panel.tsx) uses the company returned by Operating metrics.
Operators can find expired HTTP heartbeats even when no work item links to the run.
The panel uses the existing operator proxy and a separate confirmation for each recovery.
The panel confirms recovery only when the receipt matches the requested run, the `failed` state and the `operator_reviewed_retry` handoff.
After reconciliation, the operator must decide whether to retry the failed run.
Opening another review clears the previous success message. An empty page can still have earlier entries.
Return to the first page to check for other runs.
Pause, resume and terminate remain available only for running process adapters.
Follow the [reconciliation procedure](../docs/runbooks/product-governance.md#heartbeat-review-and-recovery) before submitting a decision.

If Run or Retry returns `work_item_owner_changed`, Workflow Desk refreshes the work items, approvals and selected activity.
Check both owners and the current approval before you submit another request.
The desk does not retry the operation automatically.
If the work item remains blocked, verify the assignment before you change the status to Ready.
A status change alone preserves both owners. To reassign the work, enter the new agent ID in Edit.
If you change the status and the agent together, the desk sends one status request with the new agent ID.
If the service rejects the transition, neither change takes effect.
If the reply does not arrive, check the current status and owners before you try again.
The dialog discards unsaved edits if the company, work item, status or either owner changes.

## Reviewing manual wakeups

Open **Approvals** to review a manual wakeup sent with an `Idempotency-Key` header.
The agent page omits this header for **Start** and **Restart**. Only keyed requests have this review summary.
Workflow Desk also shows pending reviews for the selected work item.
Check the company, executor, adapter, cost ceiling and expiry against the original request.
Compare the goal and both owners when the request includes those links.
The summary omits the input and request key. Check the original input before you approve.

Approval alone leaves the executor idle. The requesting client must [repeat the original manual wakeup](../docs/guides/api-reference.md#retry-a-manual-wakeup).
**Run work** and **Retry** use separate approvals.
If either owner changes, check the new assignment and request a fresh review.

## Execution approvals after reassignment

Workflow Desk checks up to 50 reviews for the selected work item.
It matches the executing agent and both owners before it offers an approved request.
For each request key, a recorded use, an invalid timestamp or a tie for the latest review blocks reuse.
Changing either owner also clears the requirement intake draft and its retry key.

The desk reads `execution_work_owner` first. Only older records without that field can use the reviewed work item snapshot.
An incomplete or redacted owner record cannot establish a match.
For an older key without either snapshot, the desk requires the same agent and no assigned user.
Only the service can check the complete request, its expiry and any records outside the displayed page.

If work still awaits approval after reassignment, check the handoff first.
Use Edit to save Ready when the work can proceed. Review the current policy before choosing Run or submitting the requirement again.
This action requests a new review if the policy requires one. Otherwise, it can start execution immediately.

## Requirement Intake in Workflow Desk

Use a goal’s work item assigned to `requirement-manager` to submit requirement
source text. A persisted native HTTP run exposes the extracted requirements for
delivery review. Review the requirement and explicitly confirm the reviewed snapshot in the
confirmation dialog. The confirmed review
requires an OpenProject project ID, work package ID, and review reason to queue
the handoff for decomposition.

The operator proxy supplies server-only credentials on the existing internal API
base. It forwards only the scoped native review, confirmation, and handoff actions. A handoff
uses the current review hash and intake binding with the same requirement-specific
idempotency key on replay. From the queued work package, use **Load delivery
progress**, resolve its WBS approval in the Approvals tab and start the
approved delivery. Expand each child's QA row to see its checked revision,
report and manifest. After the last child passes, create the delivery
artifact and review it in the Artifacts tab. Acceptance and close are separate
operator actions. Reopening the work item restores the parent delivery.
The UI never posts start or complete commands automatically. After an ambiguous
command reply, it reads progress for that parent delivery. The approval and any
previously assigned run must match. If the outcome stays unclear, use
**Load delivery progress** before you resubmit the command.

## Environment and Observability

- Use the repository root `.env.example` as the environment contract.
- Do not document secrets or check local `.env` values into the repository.
- Sentry source map upload is activated by `SENTRY_AUTH_TOKEN`,
  `SENTRY_ORG`, and `SENTRY_PROJECT` during build pipelines.
- Browser telemetry should remain centralized under `src/lib/telemetry/` and
  `src/instrumentation.ts`.

## Ownership Notes

- This README owns frontend package guidance only.
- Product-wide rules belong in `SPEC.md` and the docs index.
- Repository layout and migration state belong in
  `docs/overview/project-layout.md`.
- API shape belongs in `docs/guides/api-reference.md`.
