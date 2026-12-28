import { expect, test, type Locator, type Page, type Request } from "@playwright/test";
import type { ControlPlaneTimelineItem } from "../src/entities/control-plane";
import type { ParentDelivery } from "../src/entities/control-plane/api/parent-delivery";
import { loginAsAdmin } from "./helpers/auth";
import { confirmReviewedIntake } from "./helpers/native-intake";

const enabled = process.env.E2E_NATIVE_INTAKE_REAL === "1";
const companyId = "cmp_native_browser";
const goalId = "g_native_browser";
const workItemId = "work_native_browser";
const workPath = `/api/operator/control-plane/work-items/${workItemId}`;
const deliveryPath = `${workPath}/delivery`;
const digest = /^[a-f0-9]{64}$/;
const reviewerReason = "Verified both current GitLab QA reports and accepted the delivery evidence.";

async function clickForMutation(page: Page, button: Locator, pathname: string) {
  const [response] = await Promise.all([
    page.waitForResponse((response) =>
      response.request().method() === "POST" && new URL(response.url()).pathname === pathname,
    ),
    button.click(),
  ]);
  expect(response.ok(), await response.text()).toBe(true);
  return response;
}


test.describe.configure({ timeout: 180_000 });
test.skip(!enabled, "Set E2E_NATIVE_INTAKE_REAL=1 against the isolated native intake fixture.");

test("delivers a native requirement through WBS approval, verified QA, artifact review, and close", async ({ page }, testInfo) => {
  const browserOrigin = new URL(
    process.env.PLAYWRIGHT_BASE_URL ?? `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT ?? "3100"}`,
  ).origin;
  await page.setExtraHTTPHeaders({ origin: browserOrigin });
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
    agent_id: "requirement-manager", status: "succeeded", trace_id: expect.stringMatching(/\S/),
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

  const selectors = { company_id: companyId, intake_run_id: run.run_id as string, parent_wp_id: 902 };
  const parent = page.getByRole("region", { name: "Parent delivery" });
  const loadProgress = parent.getByRole("button", { name: "Load delivery progress" });
  const readDelivery = () => page.request.get(deliveryPath, { params: selectors });
  const browserPosts = { start: 0, complete: 0 };

  async function clickWithLostDeliveryReply(command: keyof typeof browserPosts, button: Locator) {
    let committed: ParentDelivery | undefined;
    let droppedRequest: Request | undefined;
    await page.route((url) => url.pathname === `${deliveryPath}/${command}`, async (route, request) => {
      if (request.method() === "POST") {
        browserPosts[command] += 1;
        if (browserPosts[command] === 1) {
          expect(request.postDataJSON()).toEqual(selectors);
          const response = await route.fetch({ maxRetries: 0 });
          expect(response.ok(), await response.text()).toBe(true);
          committed = await response.json();
          droppedRequest = request;
          await route.abort();
          return;
        }
      }
      await route.continue();
    });

    const [recovery] = await Promise.all([
      page.waitForRequest((request) =>
        droppedRequest !== undefined && request.method() === "GET" && new URL(request.url()).pathname === deliveryPath,
      ),
      page.waitForEvent("requestfailed", (request) => request === droppedRequest),
      button.click(),
    ]);
    expect([...new URL(recovery.url()).searchParams].sort()).toEqual(Object.entries({
      ...selectors, parent_wp_id: String(selectors.parent_wp_id),
    }).sort());
    const response = await recovery.response();
    expect(response?.ok(), await response?.text()).toBe(true);
    return { committed: committed!, recovered: await response!.json() as ParentDelivery };
  }

  await expect.poll(async () => {
    const response = await readDelivery();
    return response.ok() ? (await response.json()).status : response.status();
  }, { timeout: 60_000 }).toBe("pending_approval");

  await loadProgress.click();
  await expect(parent.getByRole("status")).toHaveText("Waiting for WBS approval");
  const pending = await readDelivery();
  expect(pending.status(), await pending.text()).toBe(200);
  const { wbs_approval_id: approvalId, child_wp_ids: pendingChildren } = await pending.json() as ParentDelivery;
  expect(approvalId).toBeTruthy();
  expect(pendingChildren).toEqual([]);
  await expect(parent.getByText(`WBS approval ${approvalId}`, { exact: true })).toBeVisible();
  await expect(parent.getByRole("button", { name: "Start the approved delivery" })).toHaveCount(0);

  const approvalsPath = "/api/operator/control-plane/approvals";
  const approvalsResponse = await page.request.get(approvalsPath, {
    params: { company_id: companyId, work_item_id: workItemId, limit: 50 },
  });
  expect(approvalsResponse.status(), await approvalsResponse.text()).toBe(200);
  const { approvals } = await approvalsResponse.json();
  const linkedApprovals = approvals.filter((approval: { source_agent_id: string }) => approval.source_agent_id === "pjm-agent");
  expect(linkedApprovals).toHaveLength(1);
  expect(linkedApprovals[0]).toMatchObject({
    approval_id: approvalId, company_id: companyId, goal_id: goalId, work_item_id: workItemId,
    run_id: run.run_id, trace_id: run.trace_id, status: "pending",
    proposed_action: "Write approved decomposition for OP WP#902",
  });
  expect(linkedApprovals[0].affected_resources).toEqual([
    "openproject:project:71", "openproject:wp:902", expect.stringMatching(/^pjm:wbs:sha256:[a-f0-9]{64}$/),
  ]);
  const intentHash = linkedApprovals[0].affected_resources[2].slice("pjm:wbs:sha256:".length);
  expect(intentHash).toMatch(digest);
  expect(linkedApprovals[0].metadata.native_wbs_review).toMatchObject({
    version: 1, project_id: 71, parent_wp_id: 902, intent_hash: intentHash,
    stories: [{
      subject: "Export approved evidence", estimated_hours: 8,
      tasks: [
        { subject: "Implement export", estimated_hours: 2 },
        { subject: "Test export", estimated_hours: 1 },
      ],
    }],
  });

  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await page.getByRole("tab", { name: "Approvals", exact: true }).click();
  const approvalsPanel = page.getByRole("tabpanel", { name: "Approvals", exact: true });
  const wbsCard = approvalsPanel.getByRole("article").filter({
    has: page.getByText(String(approvalId), { exact: true }),
  });
  await expect(wbsCard.getByRole("heading", { name: "Write approved decomposition for OP WP#902" })).toBeVisible();
  for (const text of ["Export approved evidence", "Implement export", "Test export", "8 h", "2 h", "1 h"]) {
    await expect(wbsCard.getByText(text, { exact: true })).toBeVisible();
  }
  for (const width of [320, 1280]) {
    await page.setViewportSize({ width, height: 720 });
    const overflow = await wbsCard.evaluate((card) => {
      const root = document.documentElement;
      const { left, right } = card.getBoundingClientRect();
      return Math.max(
        -left,
        right - root.clientWidth,
        card.scrollWidth - card.clientWidth,
        root.scrollWidth - root.clientWidth,
      );
    });
    expect.soft(overflow, `Horizontal overflow at ${width}px`).toBe(0);
  }
  const approve = wbsCard.getByRole("button", { name: "Approve", exact: true });
  const reject = wbsCard.getByRole("button", { name: "Reject", exact: true });
  await expect(approve).toBeDisabled();
  await expect(reject).toBeEnabled();
  await wbsCard.getByRole("checkbox", { name: /reviewed.*plan/i }).check();
  await expect(approve).toBeEnabled();
  const approvalDecision = await clickForMutation(page, approve, `${approvalsPath}/${approvalId}/approve`);
  expect(approvalDecision.request().postDataJSON()).toMatchObject({ reviewed_intent_hash: intentHash });
  const approvedResponse = await page.request.get(approvalsPath, {
    params: { company_id: companyId, work_item_id: workItemId, status: "approved", limit: 50 },
  });
  expect(approvedResponse.status(), await approvedResponse.text()).toBe(200);
  expect((await approvedResponse.json()).approvals).toContainEqual(expect.objectContaining({
    approval_id: approvalId, status: "approved", resolved_by: "synthetic-delivery-reviewer",
    metadata: expect.objectContaining({ reviewed_intent_hash: intentHash }),
  }));
  await loadProgress.click();
  await expect(parent.getByRole("status")).toHaveText("WBS approved");

  const { committed: startView, recovered: recoveredStart } = await clickWithLostDeliveryReply(
    "start", parent.getByRole("button", { name: "Start the approved delivery" }),
  );
  expect(startView.delivery_run_id).toBeTruthy();
  expect(startView.delivery_run_id).not.toBe(run.run_id);
  expect(recoveredStart).toMatchObject({
    ...selectors, goal_id: goalId, work_item_id: workItemId,
    delivery_run_id: startView.delivery_run_id, wbs_approval_id: approvalId,
  });
  await expect(parent.getByRole("status")).toHaveText(
    /^(Writing work packages|Development in progress|All released children passed QA)$/,
  );

  await expect.poll(async () => {
    const response = await readDelivery();
    return response.ok() ? (await response.json()).status : response.status();
  }, { timeout: 60_000 }).toBe("ready_to_complete");
  await loadProgress.click();
  await expect(parent.getByRole("status")).toHaveText("All released children passed QA");
  const readyResponse = await readDelivery();
  expect(readyResponse.status(), await readyResponse.text()).toBe(200);
  const ready: ParentDelivery = await readyResponse.json();
  expect(ready).toMatchObject({
    company_id: companyId, goal_id: goalId, work_item_id: workItemId, intake_run_id: run.run_id,
    parent_wp_id: 902, delivery_run_id: startView.delivery_run_id, wbs_approval_id: approvalId,
    dev_handoff_event_id: expect.stringMatching(/^evt_/), child_wp_ids: [8814, 8832],
    status: "ready_to_complete",
  });

  const released = parent.getByRole("list", { name: "Released work packages" });
  await expect(released.getByRole("listitem")).toHaveCount(2);
  expect(ready.children.map((child) => child.child_wp_id)).toEqual([8814, 8832]);
  for (const child of ready.children) {
    const qa = child.qa_receipt!;
    expect(child).toMatchObject({
      status: "completed", task_id: expect.any(String), workflow_id: expect.any(String),
      forge_source_provenance: "unverified", cost: { status: "unknown" },
      qa_receipt: {
        verdict: "PASS", gitlab_project_id: 42, run_id: expect.any(String),
        source_evidence: {
          head_sha: child.child_wp_id.toString(16).padStart(40, "0"),
          report_sha256: expect.stringMatching(digest), manifest_sha256: expect.stringMatching(digest),
          scope: "runtime-python-l0",
        },
      },
    });
    expect(qa.source_evidence.files_checked).toBeGreaterThan(0);
    const row = released.getByRole("listitem").filter({
      hasText: `Work package ${child.child_wp_id} · Completed`,
    });
    await expect(row.getByText(`Dev task ${child.task_id}`, { exact: true })).toBeVisible();
    await expect(row.getByText(`Forge workflow ${child.workflow_id}`, { exact: true })).toBeVisible();
    await row.getByText(`QA PASS · GitLab 42!${qa.mr_iid}`, { exact: true }).click();
    for (const evidence of [qa.run_id, qa.source_evidence.head_sha, qa.source_evidence.report_sha256, qa.source_evidence.manifest_sha256]) {
      await expect(row.getByText(evidence, { exact: true })).toBeVisible();
    }
  }
  expect(new Set(ready.children.map((child) => child.task_id)).size).toBe(2);
  expect(new Set(ready.children.map((child) => child.workflow_id)).size).toBe(2);
  expect(new Set(ready.children.map((child) => child.qa_receipt?.run_id)).size).toBe(2);
  expect(ready.children.map((child) => child.qa_receipt?.mr_iid).sort()).toEqual([1, 2]);

  const { committed: terminal, recovered: recoveredCompletion } = await clickWithLostDeliveryReply(
    "complete", parent.getByRole("button", { name: "Create delivery artifact" }),
  );
  expect(terminal).toMatchObject({
    ...ready, status: "completed", evidence_artifact_id: expect.any(String),
    evidence_artifact_hash: expect.stringMatching(digest),
  });
  expect(recoveredCompletion).toEqual(terminal);
  await expect(parent.getByRole("status")).toHaveText("Delivery artifact ready for review");
  await expect(parent.getByText(terminal.evidence_artifact_id!, { exact: true })).toBeVisible();
  await expect(parent.getByText(terminal.evidence_artifact_hash!, { exact: true })).toBeVisible();

  await parent.getByRole("button", { name: "Review delivery artifact" }).click();
  await expect(page.getByRole("tab", { name: "Artifacts", exact: true })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByText(terminal.delivery_run_id!, { exact: true }).first()).toBeVisible();
  const artifactsResponse = await page.request.get("/api/operator/control-plane/artifacts", {
    params: { work_item_id: workItemId, run_id: terminal.delivery_run_id!, limit: 20 },
  });
  expect(artifactsResponse.status(), await artifactsResponse.text()).toBe(200);
  const { artifacts } = await artifactsResponse.json();
  expect(artifacts).toHaveLength(1);
  const [artifact] = artifacts;
  expect(artifact).toMatchObject({
    company_id: companyId, goal_id: goalId, work_item_id: workItemId,
    artifact_id: terminal.evidence_artifact_id, run_id: terminal.delivery_run_id,
    artifact_type: "run_walkthrough", content_hash: terminal.evidence_artifact_hash,
  });
  const budgetResponse = await page.request.get("/api/operator/control-plane/budgets/usage", {
    params: { run_id: terminal.delivery_run_id!, limit: 20 },
  });
  expect(budgetResponse.status(), await budgetResponse.text()).toBe(200);
  const { usage } = await budgetResponse.json();
  expect(usage.some((row: { run_id: string; cost_usd: number }) =>
    row.run_id === terminal.delivery_run_id && row.cost_usd > 0,
  )).toBe(true);

  const artifactPanel = page.getByRole("tabpanel", { name: "Artifacts", exact: true });
  await expect(artifactPanel.getByText(artifact.uri, { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Close accepted work" })).toHaveCount(0);
  await artifactPanel.getByLabel("Reviewer reason").fill(reviewerReason);
  const accepted = await clickForMutation(
    page, artifactPanel.getByRole("button", { name: "Accept artifact" }), `${workPath}/accept`,
  );
  const { acceptance } = await accepted.json();
  expect(acceptance).toMatchObject({
    acceptance_id: expect.stringMatching(/^acc_/), actor_id: "synthetic-delivery-reviewer",
    artifact_id: terminal.evidence_artifact_id, artifact_hash: terminal.evidence_artifact_hash,
    run_id: terminal.delivery_run_id, verdict: "accepted", reason: reviewerReason,
  });
  const close = await clickForMutation(page, page.getByRole("button", { name: "Close accepted work" }), `${workPath}/close`);
  expect(close.request().postDataJSON()).toMatchObject({ expected_acceptance_id: acceptance.acceptance_id });
  expect(await close.json()).toMatchObject({
    work_item_id: workItemId, status: "completed",
    metadata: { acceptance_id: acceptance.acceptance_id, accepted_artifact_id: terminal.evidence_artifact_id },
  });

  await page.reload();
  await page.getByRole("button", { name: /^Export\b/ }).click();
  const workButton = page.getByRole("button", { name: /Native browser intake/ });
  await expect(workButton).toContainText("Completed");
  await workButton.click();
  await loadProgress.click();
  await expect(parent.getByRole("status")).toHaveText("Delivery artifact ready for review");
  await expect(parent.getByText(terminal.evidence_artifact_hash!, { exact: true })).toBeVisible();
  const reloaded = await readDelivery();
  expect(reloaded.status(), await reloaded.text()).toBe(200);
  expect(await reloaded.json()).toEqual(terminal);
  expect(browserPosts).toEqual({ start: 1, complete: 1 });
  // Replay through the API client to exercise the settled command independently of the browser.
  const replay = await page.request.post(`${deliveryPath}/complete`, { data: selectors, headers: { origin: browserOrigin } });
  expect(replay.status(), await replay.text()).toBe(200);
  expect(await replay.json()).toEqual(terminal);
  expect(browserPosts).toEqual({ start: 1, complete: 1 });

  const activityLimit = 100;
  const activityResponse = await page.request.get(`${workPath}/activity`, {
    params: { company_id: companyId, limit: activityLimit },
  });
  expect(activityResponse.status()).toBe(200);
  type ActivityItem = ControlPlaneTimelineItem & { data: { detail?: { command?: string } } };
  const { activity }: { activity: ActivityItem[] } = await activityResponse.json();
  expect(activity.length).toBeLessThan(activityLimit);
  const activityScope = { company_id: companyId, work_item_id: workItemId };
  const approvalRecords = activity.filter(({ type }) => type === "approval");
  expect(approvalRecords).toMatchObject([{
    data: {
      ...activityScope, approval_id: approvalId, status: "approved", resolved_by: "synthetic-delivery-reviewer",
    },
  }]);
  const interventionEvents = activity.filter(({ type, data }) => type === "audit_event" && (
    data.action === "approval.granted" || data.action === "approval.rejected" ||
    data.action === "outcome.rejected" || data.detail?.command === "reassign"
  ));
  expect(interventionEvents).toMatchObject([{
    data: {
      ...activityScope, action: "approval.granted", target_type: "approval", target_id: approvalId,
      actor_id: "synthetic-delivery-reviewer",
    },
  }]);

  await testInfo.attach("native-parent-delivery-receipts", {
    contentType: "application/json",
    body: JSON.stringify({
      requirement_id: requirementId,
      intake_run_id: run.run_id,
      parent_wp_id: terminal.parent_wp_id,
      wbs_approval_id: terminal.wbs_approval_id,
      delivery_run_id: terminal.delivery_run_id,
      dev_handoff_event_id: terminal.dev_handoff_event_id,
      children: terminal.children.map((child) => ({
        work_package_id: child.child_wp_id,
        task_id: child.task_id,
        workflow_id: child.workflow_id,
        qa_run_id: child.qa_receipt?.run_id,
        gitlab_project_id: child.qa_receipt?.gitlab_project_id,
        mr_iid: child.qa_receipt?.mr_iid,
        checked_commit: child.qa_receipt?.source_evidence.head_sha,
        report_sha256: child.qa_receipt?.source_evidence.report_sha256,
      })),
      artifact_id: terminal.evidence_artifact_id,
      artifact_hash: terminal.evidence_artifact_hash,
      work_status: "completed",
    }, null, 2),
  });
});
