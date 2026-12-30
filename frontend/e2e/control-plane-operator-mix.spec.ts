import { expect, test, type Page } from "@playwright/test";
import type {
  ControlPlaneApprovalListResponse,
  ControlPlaneArtifactListResponse,
  ControlPlaneBudgetUsageListResponse,
  ControlPlaneRunListResponse,
  ControlPlaneWorkItemActivityResponse,
  ControlPlaneWorkItemRunResult,
} from "../src/entities/control-plane";
import { loginAsAdmin } from "./helpers/auth";

const api = "/api/operator/control-plane";
const companyId = "cmp_roadmap_browser";
const goalId = "g_browser";
const agentId = "dev-browser";
const operatorId = "browser-operator";
const scenarios = [
  "accepted", "timeout_replay", "approval_denied", "budget_denied", "cross_company_denied",
] as const;
type Scenario = typeof scenarios[number];

test.describe.configure({ timeout: 420_000, retries: 0 });
test.skip(process.env.REAL_OPERATOR_MIX_E2E !== "1", "Use the isolated real Control Plane fixture.");

async function runScenario(page: Page, origin: string, round: number, scenario: Scenario) {
  const commands: { command: string; status: number; http_ms: number }[] = [];
  const title = `Operator mix ${round} ${scenario}`;
  const created = await page.request.post(`${api}/work-items`, {
    headers: { origin },
    data: {
      company_id: companyId, goal_id: goalId, owner_agent_id: agentId,
      title, status: "ready", approval_required: true,
    },
  });
  expect(created.status()).toBe(201);
  const { work_item_id: workItemId } = await created.json();
  const scope = { company_id: companyId, goal_id: goalId, work_item_id: workItemId };
  expect(workItemId).toMatch(/^work_/);
  const workPath = `${api}/work-items/${workItemId}`;
  const runPath = `${workPath}/run`;
  const workItem = page.getByRole("button").filter({ has: page.getByText(title, { exact: true }) });
  const runButton = page.getByRole("button", { name: "Run work", exact: true });
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await workItem.click();
  await expect(runButton).toBeEnabled();
  if (process.env.REAL_OPERATOR_MIX_WIDE === "1") {
    const count = round * scenarios.length + scenarios.indexOf(scenario) + 1;
    const fixtureGoals = page.getByRole("button").filter({ has: page.getByText(/^Fixture goal /) });
    await expect(fixtureGoals).toHaveCount(99);
    await expect(fixtureGoals.filter({ hasText: "Active" })).toHaveCount(99);
    const browserGoal = page.getByRole("button").filter({ has: page.getByText(goalId, { exact: true }) });
    await expect(browserGoal).toHaveCount(1);
    await expect(browserGoal).toContainText("Active");
    await expect(page.getByText(/^Fixture work /)).toHaveCount(100 - count);
    await expect(page.locator("button").getByText(/^Operator mix [0-9]+ /)).toHaveCount(count);
  }

  const read = async <T>(path: string, params: Record<string, string>): Promise<T> => {
    const response = await page.request.get(path, { params });
    expect(response.status()).toBe(200);
    return response.json();
  };
  const readApprovals = () => read<ControlPlaneApprovalListResponse>(`${api}/approvals`, {
    company_id: companyId, work_item_id: workItemId,
  });
  const readRuns = () => read<ControlPlaneRunListResponse>(`${api}/runs`, { work_item_id: workItemId });
  const readArtifacts = () => read<ControlPlaneArtifactListResponse>(`${api}/artifacts`, { work_item_id: workItemId });
  const post = async (command: string, path: string, send: () => Promise<unknown>) => {
    const [response] = await Promise.all([
      page.waitForResponse((response) => response.request().method() === "POST" && new URL(response.url()).pathname === path),
      send(),
    ]);
    expect(await response.finished()).toBeNull();
    const http_ms = response.request().timing().responseEnd;
    expect(http_ms).toBeGreaterThanOrEqual(0);
    commands.push({ command, status: response.status(), http_ms });
    return response;
  };
  const verifyDenial = async () => {
    const [{ runs }, { artifacts }] = await Promise.all([readRuns(), readArtifacts()]);
    expect(runs).toHaveLength(0);
    expect(artifacts).toHaveLength(0);
    await expect(page.getByRole("button", { name: "Close accepted work" })).toHaveCount(0);
  };

  if (scenario === "budget_denied") {
    const budget = await page.request.post(`${api}/budgets/policies`, {
      headers: { origin },
      data: { company_id: companyId, scope: "work_item", scope_id: workItemId, period: "total", limit_usd: 0.01 },
    });
    expect(budget.status()).toBe(201);
  }

  const started = performance.now();
  const sample = (accepted: boolean, cost_usd = 0, input_tokens = 0, output_tokens = 0) => ({
    kind: "operator_mix_case", round, scenario, workflow_ms: performance.now() - started,
    commands, accepted, cost_usd, input_tokens, output_tokens,
  });

  if (scenario === "cross_company_denied") {
    const denied = await post("cross_company_run", runPath, () => page.evaluate(async (path) => {
      const response = await fetch(path, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ company_id: "cmp_operator_mix_other", idempotency_key: "operator-mix-scope-check" }),
      });
      await response.text();
    }, runPath));
    expect(denied.status()).toBe(403);
    expect((await denied.json()).detail).toBe("operator_scope_denied");
    const result = sample(false);
    await verifyDenial();
    expect((await readApprovals()).approvals).toHaveLength(0);
    return result;
  }

  const gated = await post("run_requires_approval", runPath, () => runButton.click());
  expect(gated.status()).toBe(403);
  expect((await gated.json()).detail).toBe("execution_approval_required");
  const { approvals } = await readApprovals();
  expect(approvals).toHaveLength(1);
  const [approval] = approvals;
  const { execution_key: key, execution_intent_hash: hash, cost_ceiling_usd: ceiling } = approval.metadata;
  expect(key).toBe(gated.request().postDataJSON().idempotency_key);
  expect(key).toMatch(/\S/);
  expect(hash).toMatch(/^[a-f0-9]{64}$/);
  expect(Number(ceiling)).toBe(0.10);
  expect(approval).toMatchObject({
    ...scope, status: "pending", source_agent_id: agentId, requested_by: operatorId, run_id: null,
    metadata: {
      execution_namespace: "work_item_run",
      execution_work_owner: { owner_agent_id: agentId, owner_user_id: null },
    },
  });

  await page.getByRole("tab", { name: "Approvals" }).click();
  const panel = page.getByRole("tabpanel", { name: "Approvals" });
  const details = panel.locator("dl").filter({ hasText: approval.approval_id });
  for (const value of [companyId, workItemId, agentId, `${ceiling} (USD)`]) {
    await expect(details).toContainText(value);
  }
  const reject = scenario === "approval_denied";
  const decision = reject ? "reject" : "approve";
  const decisionButton = panel.getByRole("button", { name: reject ? "Reject" : "Approve", exact: true });
  const decided = await post(decision, `${api}/approvals/${approval.approval_id}/${decision}`, () => decisionButton.click());
  expect(decided.status()).toBe(200);
  expect(await decided.json()).toMatchObject({ approval_id: approval.approval_id, approved: !reject });

  if (reject) {
    await expect(panel.getByText("Rejected", { exact: true })).toBeVisible();
    const result = sample(false);
    await expect(runButton).toHaveCount(0);
    expect((await readApprovals()).approvals).toMatchObject([{
      approval_id: approval.approval_id, status: "rejected", resolved_by: operatorId, run_id: null,
    }]);
    await verifyDenial();
    return result;
  }

  let lost: { body: string | null; reply: ControlPlaneWorkItemRunResult } | undefined;
  let response;
  if (scenario === "timeout_replay") {
    await page.route((url) => url.pathname === runPath, async (route) => {
      const sent = performance.now();
      const upstream = await route.fetch();
      expect(upstream.status()).toBe(200);
      lost = { body: route.request().postData(), reply: await upstream.json() };
      commands.push({ command: "run_lost_upstream", status: upstream.status(), http_ms: performance.now() - sent });
      await route.abort("timedout");
    }, { times: 1 });
    await runButton.click();
    const resend = page.getByRole("button", { name: "Resend original request" });
    await expect(resend).toBeEnabled();
    response = await post("run_replay", runPath, () => resend.click());
    expect(lost).toBeDefined();
    expect(response.request().postData()).toBe(lost?.body);
  } else {
    response = await post("run_approved", runPath, () => runButton.click());
  }
  expect(response.request().postDataJSON().idempotency_key).toBe(key);

  if (scenario === "budget_denied") {
    expect(response.status()).toBe(403);
    expect((await response.json()).detail).toBe("execution_budget_exceeded");
    await expect(page.getByRole("alert").filter({ hasText: "execution_budget_exceeded" })).toBeVisible();
    const result = sample(false);
    expect((await readApprovals()).approvals).toMatchObject([{
      approval_id: approval.approval_id, status: "approved", resolved_by: operatorId, run_id: null,
    }]);
    await verifyDenial();
    return result;
  }

  expect(response.status()).toBe(200);
  const reply: ControlPlaneWorkItemRunResult = await response.json();
  const runId = reply.run.run_id;
  const artifactId = reply.evidence_artifact_id;
  expect(reply.run).toMatchObject({
    ...scope, agent_id: agentId, status: "succeeded", cost_usd: 0.02, input_tokens: 0, output_tokens: 0,
  });
  expect(artifactId).toMatch(/\S/);
  if (lost) expect(reply).toEqual(lost.reply);

  await page.getByRole("tab", { name: "Artifacts" }).click();
  const report = page.getByRole("region", { name: "Synthetic operating report" });
  await expect(report.getByText("$42,000.00", { exact: true })).toBeVisible();
  const reason = "Reviewed the synthetic operating report and accepted its evidence.";
  await page.getByLabel("Reviewer reason").fill(reason);
  const accept = page.getByRole("button", { name: "Accept artifact", exact: true });
  const receipt = await post("accept", `${workPath}/accept`, () => accept.click());
  const acceptance_receipt_ms = performance.now() - started;
  expect(receipt.status()).toBe(200);
  const { acceptance } = await receipt.json();
  expect(acceptance).toMatchObject({
    acceptance_id: expect.stringMatching(/^acc_/), artifact_id: artifactId, run_id: runId,
    verdict: "accepted", actor_id: operatorId, reason,
  });
  const close = page.getByRole("button", { name: "Close accepted work" });
  await expect(close).toBeEnabled();
  const result = { ...sample(true, 0.02), acceptance_receipt_ms };

  const [{ runs }, { artifacts }, { usage }, activity, persistedApprovals] = await Promise.all([
    readRuns(), readArtifacts(),
    read<ControlPlaneBudgetUsageListResponse>(`${api}/budgets/usage`, { run_id: runId }),
    read<ControlPlaneWorkItemActivityResponse>(`${workPath}/activity`, { company_id: companyId }),
    readApprovals(),
  ]);
  expect(runs).toMatchObject([reply.run]);
  expect(artifacts).toMatchObject([{
    ...scope, artifact_id: artifactId, run_id: runId, artifact_type: "run_walkthrough",
    content_hash: acceptance.artifact_hash, metadata: { evidence: { status: "succeeded" } },
  }]);
  expect(usage).toMatchObject([{ run_id: runId, cost_usd: 0.02, input_tokens: 0, output_tokens: 0 }]);
  expect(persistedApprovals.approvals).toMatchObject([{
    approval_id: approval.approval_id, status: "approved", resolved_by: operatorId, run_id: runId,
    metadata: { execution_key: key, execution_intent_hash: hash, consumed_execution_id: usage[0].metadata.execution_id },
  }]);
  expect(activity.work_item.metadata).toMatchObject({
    acceptance_id: acceptance.acceptance_id, accepted_artifact_id: artifactId,
  });
  expect(activity.activity).toContainEqual(expect.objectContaining({
    type: "audit_event",
    data: expect.objectContaining({
      action: "outcome.accepted", actor_id: operatorId, run_id: runId, target_id: artifactId,
      detail: expect.objectContaining({ acceptance_id: acceptance.acceptance_id }),
    }),
  }));
  const [closed] = await Promise.all([
    page.waitForResponse((response) => response.request().method() === "POST" &&
      new URL(response.url()).pathname === `${workPath}/close`),
    close.click(),
  ]);
  expect(closed.status()).toBe(200);
  expect(closed.request().postDataJSON().expected_acceptance_id).toBe(acceptance.acceptance_id);
  await expect(workItem.getByText("Completed", { exact: true })).toBeVisible();
  return result;
}

test("measures the real operator workflow mix", async ({ page, baseURL }) => {
  expect(baseURL).toBeDefined();
  const origin = new URL(baseURL!).origin;
  await page.setExtraHTTPHeaders({ origin });
  await loginAsAdmin(page, "/en/workflows");

  for (const scenario of scenarios) await runScenario(page, origin, 0, scenario);

  const rounds = process.env.REAL_OPERATOR_MIX_SMOKE === "1" ? 1 : 6;
  const started = performance.now();
  for (let round = 1; round <= rounds; round += 1) {
    for (const scenario of scenarios) {
      const result = await test.step(`Round ${round} ${scenario}`, () => runScenario(page, origin, round, scenario));
      console.log(JSON.stringify(result));
    }
  }
  console.log(JSON.stringify({
    kind: "operator_mix_summary", warmup_rounds: 1, measured_rounds: rounds,
    measured_samples: rounds * scenarios.length, measured_mix_ms: performance.now() - started,
  }));
});
