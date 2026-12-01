import { expect, test } from "@playwright/test";
import { loginAsAdmin } from "./helpers/auth";
import { confirmReviewedIntake } from "./helpers/native-intake";

const enabled = process.env.E2E_NATIVE_INTAKE_REAL === "1";
const companyId = "cmp_native_browser";
const goalId = "g_native_browser";
const workItemId = "work_native_browser";

test.describe.configure({ timeout: 180_000 });
test.skip(!enabled, "Set E2E_NATIVE_INTAKE_REAL=1 against the isolated native intake fixture.");

test("records, confirms, and queues a scoped native requirement through the real Workflow Desk", async ({ page }) => {
  await loginAsAdmin(page, "/en/workflows");
  await page.getByRole("button", { name: /^Export\b/ }).click();
  await page.getByRole("button", { name: /Native browser intake/ }).click();
  await page.getByLabel("Requirement source text").fill("Export reviewed evidence for the selected work.");
  const [runResponse] = await Promise.all([
    page.waitForResponse((response) =>
      response.request().method() === "POST" &&
      new URL(response.url()).pathname === `/api/operator/control-plane/work-items/${workItemId}/run`,
    ),
    page.getByRole("button", { name: "Run requirement intake" }).click(),
  ]);
  expect(runResponse.status(), await runResponse.text()).toBe(200);
  const { run, output } = await runResponse.json();
  expect(run).toMatchObject({
    company_id: companyId, goal_id: goalId, work_item_id: workItemId,
    agent_id: "requirement-manager", status: "succeeded",
  });
  expect(output).toMatchObject({ adapter: "http", status: "recorded", native_request_hash: expect.stringMatching(/^[a-f0-9]{64}$/) });
  const [requirementId] = output.response.native_result.requirement_ids as string[];
  expect(requirementId).toBeTruthy();

  const reviewUrl = `/api/operator/requirements/${requirementId}/delivery-review`;
  const binding = { control_plane_run_id: run.run_id, native_request_hash: output.native_request_hash };
  const scope = { control_plane_run_id: run.run_id, goal_id: goalId, work_item_id: workItemId };
  const review = await page.request.get(reviewUrl, { params: scope });
  expect(review.status(), await review.text()).toBe(200);
  expect(await review.json()).toMatchObject({ requirement_id: requirementId, company_id: companyId, status: "pending", native_intake: binding });
  const denied = await page.request.get(reviewUrl, { params: { ...scope, goal_id: "g_native_browser_other" } });
  expect(denied.status(), await denied.text()).toBe(409);

  await page.getByLabel("Extracted requirement").selectOption(requirementId);
  await page.getByRole("button", { name: "Load delivery review" }).click();
  await expect(page.getByRole("button", { name: "Queue handoff" })).toHaveCount(0);
  await confirmReviewedIntake(page, requirementId);
  await page.getByRole("button", { name: "Load delivery review" }).click();
  await page.getByLabel("OpenProject project ID").fill("71");
  await page.getByLabel("OpenProject work package ID").fill("902");
  await page.getByLabel("Delivery review reason").fill("Reviewed the current requirement and its source run.");
  const [handoff] = await Promise.all([
    page.waitForResponse((response) =>
      response.request().method() === "POST" &&
      new URL(response.url()).pathname === `/api/operator/requirements/${requirementId}/delivery-handoff`,
    ),
    page.getByRole("button", { name: "Queue handoff" }).click(),
  ]);
  expect(handoff.ok(), await handoff.text()).toBe(true);
  expect(await handoff.json()).toMatchObject({
    company_id: companyId, goal_id: goalId, work_item_id: workItemId, requirement_id: requirementId,
    project_id: 71, wp_id: 902, native_intake: binding, status: "queued_for_decomposition",
  });
  await expect(page.getByText("Handoff queued for decomposition.")).toBeVisible();
});
