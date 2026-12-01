import { expect, test, type Page } from "@playwright/test";
import { loginAsAdmin } from "./helpers/auth";
import { confirmReviewedIntake } from "./helpers/native-intake";

const companyId = "company_native_e2e";
const goalId = "goal_native_e2e";
const runId = "run_native_e2e";
const workItemId = "work_native_e2e";
const otherWorkItemId = "work_native_other";
const requirementId = "req_native_e2e";
const requirementHash = "a".repeat(64);
const changedHash = "c".repeat(64);
const binding = { control_plane_run_id: runId, native_request_hash: "b".repeat(64) };
const dates = { created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" };
const scope = { company_id: companyId, goal_id: goalId, work_item_id: workItemId };
const output = { adapter: "http", status: "recorded", native_request_hash: binding.native_request_hash, response: { native_result: { requirement_ids: [requirementId] } } };
const runBinding = { ...scope, run_id: runId, agent_id: "requirement-manager", status: "succeeded" };
const run = {
  ...runBinding, trace_id: "trace_native_e2e", metadata: { adapter_type: "http" },
  output_events: [{
    source_agent: "requirement-manager", event_type: "agent.wakeup-completed",
    payload: { ...runBinding, output },
  }],
  started_at: dates.created_at, completed_at: dates.updated_at,
};
const work = {
  ...scope, ...dates, title: "Native intake work", description: "", status: "ready",
  priority: "medium", owner_agent_id: "requirement-manager", owner_user_id: null,
  source: "manual", dependencies: [], approval_required: false, metadata: {},
};

async function mockNativeApi(page: Page) {
  const commands: unknown[] = [];
  const handoffs: unknown[] = [];
  const confirmations: unknown[] = [];
  const fixture = { confirmed: false, changed: false, reviewDenied: false, confirmationDenied: false, commands, confirmations, handoffs };
  const reviewedRequirement = () => ({
    requirement_id: requirementId, company_id: companyId, title: "Reviewed intake requirement",
    description: "Use the supplied evidence to plan delivery.", status: fixture.confirmed ? "confirmed" : fixture.changed ? "changed" : "pending",
    confirmed_by: fixture.confirmed ? "human:reviewer" : null,
    requirement_hash: fixture.changed ? changedHash : requirementHash, native_intake: binding,
  });
  await page.route("**/api/operator/control-plane/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const currentWork = commands.length ? { ...work, status: "blocked" } : work;
    switch (url.pathname.split("/control-plane/")[1]) {
      case "goals":
        return route.fulfill({ json: { goals: [{
          ...dates, company_id: companyId, goal_id: goalId, title: "Native intake goal", status: "active",
          description: "", success_metric: "Reviewed intake", current_value: 0, target_value: 1, metadata: {}, tags: [],
        }], total: 1 } });
      case "work-items":
        return route.fulfill({ json: { work_items: [
          currentWork, { ...work, work_item_id: otherWorkItemId, title: "Other intake work" },
        ], total: 2 } });
      case "runs":
        return route.fulfill({ json: { runs: commands.length && url.searchParams.get("work_item_id") === workItemId ? [run] : [] } });
      case `work-items/${workItemId}/run`:
        commands.push(request.postDataJSON());
        return route.fulfill({ json: { work_item: { ...work, status: "blocked" }, run, output } });
      case "approvals":
        return route.fulfill({ json: { approvals: [], total: 0 } });
      case "operating-metrics":
        return route.fulfill({ status: 404, json: { detail: "No operating metrics fixture" } });
      default:
        return route.fulfill({ json: {} });
    }
  });
  await page.route(`**/api/operator/requirements/${requirementId}/**`, async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (request.method() === "GET" && url.pathname.endsWith("/delivery-review")) {
      expect(Object.fromEntries(url.searchParams)).toEqual({
        control_plane_run_id: runId, goal_id: goalId, work_item_id: workItemId,
      });
      if (fixture.reviewDenied) return route.fulfill({ status: 403, json: { detail: "operator_scope_denied" } });
      return route.fulfill({ json: reviewedRequirement() });
    }
    if (request.method() === "PUT" && url.pathname.endsWith("/delivery-confirm")) {
      confirmations.push(request.postDataJSON());
      if (fixture.confirmationDenied) return route.fulfill({ status: 409, json: { detail: "delivery_requirement_changed" } });
      fixture.confirmed = true;
      return route.fulfill({ json: reviewedRequirement() });
    }
    expect(request.method()).toBe("POST");
    expect(url.pathname.endsWith("/delivery-handoff")).toBe(true);
    handoffs.push(request.postDataJSON());
    return route.fulfill({ status: 202, json: {
      ...scope, requirement_id: requirementId, requirement_hash: requirementHash,
      native_intake: binding, event_id: "evt_native_e2e", status: "queued_for_decomposition", project_id: 17, wp_id: 37,
    } });
  });
  return fixture;
}

async function runIntake(page: Page) {
  await loginAsAdmin(page, "/en/workflows");
  await page.getByLabel("Requirement source text").fill("Add an operator export for reviewed evidence.");
  await page.getByRole("button", { name: "Run requirement intake" }).click();
  await page.getByRole("button", { name: "Load delivery review" }).click();
}

test("reviews a persisted native intake and queues one confirmed handoff", async ({ page }) => {
  const fixture = await mockNativeApi(page);
  await runIntake(page);
  await expect(page.getByRole("heading", { name: "Reviewed intake requirement" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Queue handoff" })).toHaveCount(0);
  await confirmReviewedIntake(page, requirementId);
  expect(fixture.confirmed).toBe(true);

  // A reload proves the fresh review can recover the same persisted run.
  await page.reload();
  await page.getByRole("button", { name: "Load delivery review" }).click();
  await page.getByLabel("OpenProject project ID").fill("17");
  await page.getByLabel("OpenProject work package ID").fill("37");
  await page.getByLabel("Delivery review reason").fill("Confirmed evidence matches this work.");
  await page.getByRole("button", { name: "Queue handoff" }).click();
  await expect(page.getByText("Handoff queued for decomposition.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Queue handoff" })).toHaveCount(0);
  expect(fixture.commands).toEqual([{
    company_id: companyId, agent_id: "requirement-manager",
    input: { action: "ingest", content: "Add an operator export for reviewed evidence." },
    idempotency_key: expect.stringMatching(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i),
  }]);
  expect(fixture.confirmations).toEqual([{ ...scope, requirement_hash: requirementHash, native_intake: binding }]);
  expect(fixture.handoffs).toEqual([{
    ...scope, project_id: 17, wp_id: 37, reason: "Confirmed evidence matches this work.",
    requirement_hash: requirementHash, native_intake: binding,
  }]);
});

test("reconfirms a changed snapshot and clears a review after denial or switching work", async ({ page }) => {
  const fixture = await mockNativeApi(page);
  fixture.confirmationDenied = true;
  await runIntake(page);
  await page.getByRole("button", { name: "Confirm Requirement", exact: true }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(page.getByText("Confirmation could not be verified. Reload the delivery review.")).toBeVisible();
  expect(fixture.confirmed).toBe(false);
  await expect(page.getByRole("button", { name: "Queue handoff" })).toHaveCount(0);

  fixture.confirmationDenied = false;
  fixture.changed = true;
  await page.getByRole("button", { name: "Load delivery review" }).click();
  await confirmReviewedIntake(page, requirementId);
  await expect(page.getByLabel("OpenProject project ID")).toBeVisible();
  expect(fixture.confirmations).toEqual([
    { ...scope, requirement_hash: requirementHash, native_intake: binding },
    { ...scope, requirement_hash: changedHash, native_intake: binding },
  ]);

  fixture.reviewDenied = true;
  await page.getByRole("button", { name: "Load delivery review" }).click();
  await expect(page.getByText("Delivery review is unavailable for this requirement and run.")).toBeVisible();
  await expect(page.getByLabel("OpenProject project ID")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Queue handoff" })).toHaveCount(0);

  fixture.reviewDenied = false;
  await page.getByRole("button", { name: "Load delivery review" }).click();
  await expect(page.getByLabel("OpenProject project ID")).toBeVisible();
  await page.getByRole("button", { name: /Other intake work/ }).click();
  await expect(page.getByLabel("Requirement source text")).toBeVisible();
  await expect(page.getByLabel("Extracted requirement")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Queue handoff" })).toHaveCount(0);
  expect(fixture.handoffs).toHaveLength(0);
});
