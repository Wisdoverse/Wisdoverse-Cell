import { test, expect, type Page } from "@playwright/test";
import type { ControlPlaneAgentDefinition } from "@/entities/agent";
import type { ControlPlaneAgentRun } from "@/entities/control-plane";
import { loginAsAdmin } from "./helpers/auth";

const NOW = new Date().toISOString();

const seededAgent = (
  agentId: string,
  displayName: string,
  domain: string,
): ControlPlaneAgentDefinition => ({
  role_id: `role_${agentId}`,
  company_id: "cmp_e2e",
  agent_id: agentId,
  display_name: displayName,
  agent_kind: "business_runtime_agent",
  interaction_mode: "direct",
  role: agentId,
  title: displayName,
  domain,
  reports_to_agent_id: null,
  adapter_type: "builtin",
  adapter_config: {},
  context_sources: [],
  capabilities: [],
  responsibilities: [],
  subscribed_events: [],
  published_events: [],
  permissions: [],
  budget_policy_id: null,
  escalation_policy: {},
  status: "active",
  created_by: "e2e",
  metadata: {},
  created_at: NOW,
  updated_at: NOW,
});

const seededRun = (
  agentId: string,
  status: ControlPlaneAgentRun["status"],
): ControlPlaneAgentRun => ({
  run_id: `run_${agentId}`,
  company_id: "cmp_e2e",
  agent_id: agentId,
  status,
  trace_id: null,
  goal_id: null,
  work_item_id: null,
  trigger_event_id: null,
  input_event: null,
  output_events: [],
  started_at: NOW,
  completed_at: status === "succeeded" ? NOW : null,
  error_category: null,
  error_message: null,
  last_successful_step: null,
  cost_usd: 0,
  input_tokens: 0,
  output_tokens: 0,
  metadata: {},
});

function metricValue(page: Page, label: string) {
  return page.getByText(label, { exact: true }).and(page.locator("p")).locator("..").locator("div");
}

// The development server compiles the login and home routes on demand.
test.describe.configure({ timeout: 180_000 });

const agents = [
  seededAgent("e2e-requirement-manager", "Fixture Requirement Manager", "product"),
  seededAgent("e2e-dev-agent", "Fixture Dev Agent", "engineering"),
];

const scenarios = [
  { status: "succeeded", runningCount: "0", runtimeLabel: "Idle" },
  { status: "running", runningCount: "1", runtimeLabel: "Running" },
] as const;

for (const { status, runningCount, runtimeLabel } of scenarios) {
  test(`Home shows Running = ${runningCount} for a ${status} run`, async ({ page }) => {
    page.setDefaultNavigationTimeout(120_000);
    page.setDefaultTimeout(120_000);
    const run = seededRun(agents[1].agent_id, status);
    const responses = {
      agents: { agents, total: agents.length },
      runs: { runs: [run], total: 1 },
      "work-items": { work_items: [], total: 0 },
      approvals: { approvals: [], total: 0 },
    };
    for (const [resource, json] of Object.entries(responses)) {
      await page.route(
        (url) => url.pathname === `/api/operator/control-plane/${resource}`,
        (route) => route.fulfill({ json }),
      );
    }

    await loginAsAdmin(page, "/en/home");

    await expect(page.getByText(`${run.agent_id} / ${status}`, { exact: true })).toBeVisible();
    const devAgent = page.getByRole("button", { name: /Fixture Dev Agent/ });
    await expect(devAgent.getByText(runtimeLabel, { exact: true })).toBeVisible();
    const requirementManager = page.getByRole("button", { name: /Fixture Requirement Manager/ });
    await expect(requirementManager.getByText("Idle", { exact: true })).toBeVisible();

    await expect(metricValue(page, "Running")).toHaveText(runningCount);
    await expect(metricValue(page, "Need Attention")).toHaveText("0");
    await expect(metricValue(page, "Errors")).toHaveText("0");
    await expect(metricValue(page, "Pending Approvals")).toHaveText("0");
    await expect(page.getByText("No pending approvals", { exact: true })).toBeVisible();
  });
}
