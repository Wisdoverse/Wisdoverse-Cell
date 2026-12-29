import { expect, test, type Locator } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";
import type { ControlPlaneTimelineItem } from "../src/entities/control-plane";
import { loginAsAdmin } from "./helpers/auth";

/**
 * Opt-in full-stack acceptance for an isolated PostgreSQL-backed Control Plane.
 * Unlike control-plane-workflow.spec.ts, this spec never intercepts API calls:
 * the browser uses the authenticated Next.js operator proxy and asserts the
 * durable objects returned by the real backend.
 */
const enabled = process.env.REAL_CONTROL_PLANE_E2E === "1";
const goalId = process.env.REAL_CONTROL_PLANE_GOAL_ID ?? "g_browser";
const companyId = process.env.REAL_CONTROL_PLANE_COMPANY_ID ?? "cmp_roadmap_browser";
const ownerAgentId = process.env.REAL_CONTROL_PLANE_AGENT_ID ?? "dev-browser";
const failingAgentId = process.env.REAL_CONTROL_PLANE_FAILING_AGENT_ID ?? "dev-browser-fail";

test.describe.configure({ timeout: 180_000 });
test.skip(!enabled, "Set REAL_CONTROL_PLANE_E2E=1 against the isolated real Control Plane fixture.");

test("recovers a failed run and closes work only after a persisted artifact acceptance", async ({ page }) => {
  // The proxy requires an Origin check on writes. Keep it explicit in this
  // isolated browser fixture so the request carries the same origin as the
  // page even when the installed headless Chromium omits it on same-origin
  // fetches.
  const browserOrigin = new URL(
    process.env.PLAYWRIGHT_BASE_URL ??
      `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT ?? "3100"}`,
  ).origin;
  await page.setExtraHTTPHeaders({ origin: browserOrigin });
  const title = `Weekly operating report ${new Date().toISOString()}`;
  const reviewerReason = "Inspected the real run output and accepted the evidence.";
  const rejectionReason = "Initial review withheld acceptance of the report.";
  const workItemButton = page.getByRole("button").filter({ has: page.getByText(title, { exact: true }) });

  await loginAsAdmin(page, "/en/workflows");

  const goalsResponse = await page.request.get("/api/operator/control-plane/goals?limit=100");
  expect(goalsResponse.status()).toBe(200);
  const goals = await goalsResponse.json();
  expect(goals.goals.some((item: { goal_id: string }) => item.goal_id === goalId)).toBeTruthy();

  // Create from the visible operator flow. The fixture supplies the goal and a
  // local-process agent; assignment is then changed through the edit dialog.
  const editWorkDialog = page.getByRole("dialog", { name: "Edit Work", exact: true });
  await expect(page.getByRole("button", { name: "New Work" })).toBeEnabled();
  await page.getByRole("button", { name: "New Work" }).click();
  await page.getByLabel("Work item title").fill(title);
  await page.getByLabel("Description").fill("Produce and review a real backend acceptance artifact.");
  await page.getByRole("checkbox", { name: "Require human approval for all executions" }).check();
  await page.getByRole("button", { name: "Create", exact: true }).click();

  await expect(workItemButton).toBeVisible();
  await page.getByRole("button", { name: "Edit Work" }).click();
  await editWorkDialog.getByLabel("Owner agent", { exact: true }).fill(failingAgentId);
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(workItemButton.getByText(failingAgentId, { exact: true })).toBeVisible();

  const workItemsBeforeRunResponse = await page.request.get(
    `/api/operator/control-plane/work-items?goal_id=${encodeURIComponent(goalId)}&limit=100`,
  );
  expect(workItemsBeforeRunResponse.status()).toBe(200);
  const workItemsBeforeRun = await workItemsBeforeRunResponse.json();
  const createdWorkItem = workItemsBeforeRun.work_items.find((item: { title: string }) => item.title === title);
  expect(createdWorkItem).toMatchObject({
    company_id: companyId,
    goal_id: goalId,
    owner_agent_id: failingAgentId,
    status: "ready",
    approval_required: true,
  });
  const workItemId = createdWorkItem.work_item_id as string;
  const runScope = { company_id: companyId, goal_id: goalId, work_item_id: workItemId };
  const workPath = `/api/operator/control-plane/work-items/${encodeURIComponent(workItemId)}`;
  const runsPath = `/api/operator/control-plane/runs?work_item_id=${encodeURIComponent(workItemId)}&limit=20`;
  const artifactsPath = `/api/operator/control-plane/artifacts?work_item_id=${encodeURIComponent(workItemId)}`;
  const approvalsPath = "/api/operator/control-plane/approvals";
  const workApprovalsPath = `${approvalsPath}?company_id=${encodeURIComponent(companyId)}&work_item_id=${encodeURIComponent(workItemId)}`;
  const metricsPath = `/api/operator/control-plane/operating-metrics?company_id=${encodeURIComponent(companyId)}`;
  const activityLimit = 100;
  const readRuns = async () => {
    const response = await page.request.get(runsPath);
    expect(response.status(), await response.text()).toBe(200);
    return response.json();
  };
  const runIds = async () => (await readRuns()).runs.map((run: { run_id: string }) => run.run_id);
  const readActivity = async () => {
    const response = await page.request.get(`${workPath}/activity`, {
      params: { company_id: companyId, limit: activityLimit },
    });
    expect(response.status(), await response.text()).toBe(200);
    return response.json();
  };
  const closeButton = page.getByRole("button", { name: "Close accepted work" });
  const runButton = page.getByRole("button", { name: "Run work", exact: true });
  const retryButton = page.getByRole("button", { name: "Retry failed run", exact: true });
  const clickAndWaitForPost = async (button: Locator, path: string) => {
    const [response] = await Promise.all([
      page.waitForResponse((response) =>
        response.request().method() === "POST" && new URL(response.url()).pathname === path,
      ),
      button.click(),
    ]);
    return response;
  };
  const approveAndResubmit = async (action: "run" | "retry", agentId: string, existingRunIds: string[]) => {
    const denied = await clickAndWaitForPost(action === "run" ? runButton : retryButton, `${workPath}/${action}`);
    expect(denied.status(), await denied.text()).toBe(403);
    expect((await denied.json()).detail).toBe("execution_approval_required");
    expect((await readActivity()).work_item).toMatchObject({
      status: "awaiting_approval", approval_required: true, owner_agent_id: agentId,
    });

    const pending = await page.request.get(`${workApprovalsPath}&status=pending`);
    expect(pending.status()).toBe(200);
    const { approvals } = await pending.json();
    expect(approvals).toHaveLength(1);
    const [approval] = approvals;
    expect(approval).toMatchObject({
      ...runScope, source_agent_id: agentId, status: "pending", requested_by: "browser-operator", run_id: null,
      metadata: {
        execution_namespace: "work_item_run",
        execution_work_owner: { owner_agent_id: agentId, owner_user_id: null },
      },
    });
    const {
      approval_id: approvalId,
      metadata: { execution_key: executionKey, execution_intent_hash: intentHash },
    } = approval;
    expect(approvalId).toMatch(/^apr_/);
    expect(executionKey).toMatch(/\S/);
    expect(intentHash).toMatch(/^[a-f0-9]{64}$/);
    expect(denied.request().postDataJSON().idempotency_key).toBe(executionKey);
    expect(await runIds()).toEqual(existingRunIds);
    const pendingMetrics = await page.request.get(metricsPath);
    expect(pendingMetrics.status(), await pendingMetrics.text()).toBe(200);
    expect(await pendingMetrics.json()).toMatchObject({
      work_items: {
        attempted: action === "run" ? 0 : 1,
        accepted: 0,
        acceptance_rate: action === "run" ? null : 0,
        approval_blocked: 1,
      },
    });

    await page.getByRole("tab", { name: "Approvals" }).click();
    const panel = page.getByRole("tabpanel", { name: "Approvals" });
    const details = panel.locator("dl").filter({ hasText: approvalId });
    for (const value of [companyId, workItemId, agentId, `${approval.metadata.cost_ceiling_usd} (USD)`]) {
      await expect(details).toContainText(value);
    }
    const approveButton = panel.getByRole("button", { name: "Approve", exact: true });
    const decision = await clickAndWaitForPost(approveButton, `${approvalsPath}/${approvalId}/approve`);
    expect(decision.status(), await decision.text()).toBe(200);
    const approved = await page.request.get(`${workApprovalsPath}&status=approved`);
    expect(approved.status()).toBe(200);
    expect((await approved.json()).approvals).toContainEqual(expect.objectContaining({
      approval_id: approvalId, status: "approved", resolved_by: "browser-operator", run_id: null,
    }));
    await expect(runButton).toBeEnabled();
    expect(await runIds()).toEqual(existingRunIds);

    const resubmitted = await clickAndWaitForPost(runButton, `${workPath}/run`);
    expect(resubmitted.request().postDataJSON().idempotency_key).toBe(executionKey);
    return { approvalId, executionKey, intentHash };
  };

  const failedApproval = await approveAndResubmit("run", failingAgentId, []);
  await expect(page.getByRole("alert").filter({ hasText: "local_adapter_failed" })).toBeVisible();
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(retryButton).toBeEnabled();
  await expect(closeButton).toHaveCount(0);

  const { runs: [failedRun, ...otherRuns] } = await readRuns();
  expect(otherRuns).toHaveLength(0);
  expect(failedRun).toMatchObject({ ...runScope, agent_id: failingAgentId, status: "failed" });
  expect(failedRun.run_id).toBeTruthy();
  const failedMetrics = await page.request.get(metricsPath);
  expect(failedMetrics.status(), await failedMetrics.text()).toBe(200);
  expect(await failedMetrics.json()).toMatchObject({
    work_items: { attempted: 1, accepted: 0, acceptance_rate: 0, rejected: 0, failed: 1, cancelled: 0, approval_blocked: 0 },
  });

  const failedArtifactsResponse = await page.request.get(artifactsPath);
  expect(failedArtifactsResponse.status()).toBe(200);
  const { artifacts: failedArtifacts } = await failedArtifactsResponse.json();
  expect(failedArtifacts).toHaveLength(1);
  const [failedArtifact] = failedArtifacts;
  expect(failedArtifact).toMatchObject({
    ...runScope,
    run_id: failedRun.run_id,
    artifact_type: "run_walkthrough",
    metadata: { evidence: { status: "failed" } },
  });
  await page.getByRole("tab", { name: "Artifacts" }).click();
  await expect(page.getByText(failedArtifact.title, { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Accept artifact" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Reject artifact" })).toHaveCount(0);
  const failedAcceptance = await page.request.post(`${workPath}/accept`, {
    headers: { origin: browserOrigin },
    data: {
      company_id: companyId,
      artifact_id: failedArtifact.artifact_id,
      verdict: "accepted",
      reason: "Check that diagnostic evidence cannot be accepted as work output.",
    },
  });
  expect(failedAcceptance.status(), await failedAcceptance.text()).toBe(400);
  expect(await failedAcceptance.text()).toContain("acceptance_successful_evidence_required");

  await page.getByRole("button", { name: "Edit Work" }).click();
  await editWorkDialog.getByLabel("Owner agent", { exact: true }).fill(ownerAgentId);
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(workItemButton.getByText(ownerAgentId, { exact: true })).toBeVisible();

  const overlappingPolicy = await page.request.post("/api/operator/control-plane/budgets/policies", {
    headers: { origin: browserOrigin },
    data: { company_id: companyId, scope: "goal", scope_id: goalId, period: "total", limit_usd: 10 },
  });
  expect(overlappingPolicy.status()).toBe(201);
  const { budget_id: goalBudgetId } = await overlappingPolicy.json();
  const successfulApproval = await approveAndResubmit("retry", ownerAgentId, [failedRun.run_id]);
  expect(successfulApproval.approvalId).not.toBe(failedApproval.approvalId);
  expect(successfulApproval.intentHash).not.toBe(failedApproval.intentHash);
  expect(successfulApproval.executionKey).not.toBe(failedApproval.executionKey);
  await page.getByRole("tab", { name: "Artifacts" }).click();
  const successfulEvidence = page.getByText(`Run evidence for ${ownerAgentId}`, { exact: true });
  await expect(successfulEvidence).toBeVisible({ timeout: 60_000 });
  const operatingReport = page.getByRole("region", { name: "Synthetic operating report" });
  await expect(operatingReport).toBeVisible();
  for (const [label, value] of [
    ["Period", "2026-Q3 sample"],
    ["Recognized revenue", "$125,000.00"],
    ["Operating expenses", "$83,000.00"],
    ["Net operating income", "$42,000.00"],
    ["Open work items", "7"],
    ["At-risk work items", "2"],
  ]) {
    const metric = operatingReport.getByText(label, { exact: true });
    await expect(metric).toBeVisible();
    await expect(metric.locator("..").getByText(value, { exact: true })).toBeVisible();
  }

  const { runs } = await readRuns();
  expect(runs).toHaveLength(2);
  expect(runs).toContainEqual(expect.objectContaining({
    ...runScope, run_id: failedRun.run_id, agent_id: failingAgentId, status: "failed",
  }));
  const run = runs.find((item: { status: string }) => item.status === "succeeded");
  expect(run).toMatchObject({
    company_id: companyId,
    goal_id: goalId,
    work_item_id: workItemId,
    agent_id: ownerAgentId,
    status: "succeeded",
  });
  expect(run.cost_usd).toBeGreaterThan(0);
  expect(run.cost_usd).toBe(0.02);
  expect(failedRun.cost_usd).toBe(0.1);
  const runId = run.run_id as string;
  expect(runId).toBeTruthy();
  expect(runId).not.toBe(failedRun.run_id);

  const artifactsResponse = await page.request.get(artifactsPath);
  expect(artifactsResponse.status()).toBe(200);
  const artifacts = await artifactsResponse.json();
  expect(artifacts.artifacts).toHaveLength(2);
  expect(artifacts.artifacts).toContainEqual(failedArtifact);
  const artifact = artifacts.artifacts.find((item: { run_id: string }) => item.run_id === runId);
  expect(artifact).toMatchObject({
    company_id: companyId,
    goal_id: goalId,
    work_item_id: workItemId,
    run_id: runId,
    artifact_type: "run_walkthrough",
    metadata: { evidence: { status: "succeeded" } },
  });
  expect(artifact.content_hash).toMatch(/^[a-f0-9]{64}$/);
  expect(artifact.uri).toContain(runId);
  const artifactText = page.getByText(artifact.artifact_id, { exact: true });
  await expect(artifactText).toBeVisible();
  const sourceArtifactId = (await artifactText.innerText()).trim();
  await expect(page.getByText(artifact.content_hash, { exact: true })).toBeVisible();

  const usageResponse = await page.request.get(
    `/api/operator/control-plane/budgets/usage?run_id=${encodeURIComponent(runId)}&limit=100`,
  );
  expect(usageResponse.status()).toBe(200);
  const { usage } = await usageResponse.json();
  expect(usage).toHaveLength(2);
  const [first, second] = usage;
  expect(first.metadata.execution_id).toBeTruthy();
  expect(first.budget_id).not.toBe(second.budget_id);
  expect([first.budget_id, second.budget_id]).toContain(goalBudgetId);
  for (const charge of usage) {
    expect(charge).toMatchObject({
      run_id: runId, cost_usd: 0.02, metadata: { execution_id: first.metadata.execution_id },
    });
  }
  const failedUsageResponse = await page.request.get(
    `/api/operator/control-plane/budgets/usage?run_id=${encodeURIComponent(failedRun.run_id)}&limit=100`,
  );
  expect(failedUsageResponse.status()).toBe(200);
  const { usage: failedUsage } = await failedUsageResponse.json();
  expect(failedUsage).toHaveLength(1);
  const [failedCharge] = failedUsage;
  expect(failedCharge).toMatchObject({
    run_id: failedRun.run_id, cost_usd: 0.1,
    metadata: { execution_id: expect.stringMatching(/\S/), failed_attempt: true, charged_ceiling: true },
  });
  expect(failedCharge.metadata.execution_id).not.toBe(first.metadata.execution_id);
  const costSummary = page.getByText("Selected run budget usage", { exact: true }).locator("..");
  await expect(costSummary.getByText("$0.02", { exact: true })).toBeVisible();
  await expect(costSummary).not.toContainText("$0.04");

  const timelineResponse = await page.request.get(
    `/api/operator/control-plane/timeline?run_id=${encodeURIComponent(runId)}&limit=100`,
  );
  expect(timelineResponse.status()).toBe(200);
  const timeline = await timelineResponse.json();
  expect(timeline.timeline.some((item: { type: string; data?: Record<string, unknown> }) => item.type === "agent_run" && item.data?.run_id === runId)).toBeTruthy();
  expect(timeline.timeline.some((item: { type: string; data?: Record<string, unknown> }) => item.type === "artifact" && item.data?.artifact_id === artifact.artifact_id)).toBeTruthy();

  await expect(closeButton).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Accept artifact" })).toBeDisabled();
  await page.getByLabel("Reviewer reason").fill(rejectionReason);
  await page.getByRole("button", { name: "Reject artifact" }).click();
  await expect(page.getByLabel("Reviewer reason")).toHaveValue("");
  await page.reload();
  await workItemButton.click();
  await page.getByRole("tab", { name: "Artifacts" }).click();
  await expect(successfulEvidence).toBeVisible();
  await expect(closeButton).toHaveCount(0);
  const rejected = await readActivity();
  const rejectionId = rejected.work_item.metadata.last_outcome_review_id;
  expect(rejectionId).toMatch(/^acc_/);
  expect(rejected.work_item.status).toBe("blocked");
  expect(rejected.work_item.metadata).not.toHaveProperty("acceptance_id");
  expect(rejected.work_item.metadata).not.toHaveProperty("accepted_artifact_id");
  const metrics = page.getByRole("region", { name: "Operating metrics", exact: true });
  const goalAcceptance = metrics.getByText("Goal-linked acceptance", { exact: true }).locator("..");
  await expect(goalAcceptance.getByText("Accepted 0 of 1 attempted work items", { exact: true })).toBeVisible();
  await expect(goalAcceptance.getByText("Failed 0 · Rejected 1", { exact: true })).toBeVisible();
  const reviewEvent = (verdict: string, reason: string, reviewId: string) => expect.objectContaining({
    type: "audit_event",
    data: expect.objectContaining({
      action: `outcome.${verdict}`,
      actor_id: "browser-operator",
      target_id: artifact.artifact_id,
      run_id: runId,
      detail: expect.objectContaining({
        acceptance_id: reviewId,
        artifact_hash: artifact.content_hash,
        reason,
      }),
    }),
  });
  expect(rejected.activity).toContainEqual(reviewEvent("rejected", rejectionReason, rejectionId));
  const prematureClose = await page.request.post(`${workPath}/close`, {
    headers: { origin: browserOrigin },
    data: { company_id: companyId },
  });
  expect(prematureClose.status(), await prematureClose.text()).toBe(409);
  expect(await prematureClose.text()).toContain("accepted_artifact_required");

  await page.getByLabel("Reviewer reason").fill(reviewerReason);
  const acceptedReview = await clickAndWaitForPost(page.getByRole("button", { name: "Accept artifact" }), `${workPath}/accept`);
  expect(acceptedReview.status(), await acceptedReview.text()).toBe(200);
  const { acceptance } = await acceptedReview.json();
  expect(acceptance).toMatchObject({ acceptance_id: expect.stringMatching(/^acc_/), actor_id: "browser-operator" });
  const acceptanceId = acceptance.acceptance_id;
  await expect(closeButton).toBeVisible();
  await page.reload();
  await workItemButton.click();
  await expect(closeButton).toBeDisabled();
  const accepted = await readActivity();
  expect(accepted.work_item.metadata.acceptance_id).toBe(acceptanceId);
  expect(acceptanceId).not.toBe(rejectionId);
  expect(accepted.work_item.metadata.accepted_artifact_id).toBe(artifact.artifact_id);
  expect(accepted.activity).toContainEqual(reviewEvent("accepted", reviewerReason, acceptanceId));
  await page.getByRole("checkbox", {
    name: `I checked acceptance ${acceptanceId} for artifact ${artifact.artifact_id}.`,
  }).check();
  await expect(closeButton).toBeEnabled();

  await expect(goalAcceptance.getByText("100%", { exact: true })).toBeVisible();
  await expect(goalAcceptance.getByText("Accepted 1 of 1 attempted work items", { exact: true })).toBeVisible();
  await expect(goalAcceptance.getByText("Failed 0 · Rejected 0", { exact: true })).toBeVisible();
  const runSuccess = metrics.getByText("Terminal run success rate", { exact: true }).locator("..");
  await expect(runSuccess.getByText("50%", { exact: true })).toBeVisible();
  await test.step("distinguish estimated execution charges from the all-attempt cost (#639)", async () => {
    const acceptedOutcomes = metrics.getByText("Accepted outcomes", { exact: true }).locator("..");
    await expect(acceptedOutcomes.getByText("1", { exact: true })).toBeVisible();
    await expect(acceptedOutcomes.getByText(/All-attempt cost.*\$0\.12\b/)).toBeVisible();
    await expect(acceptedOutcomes.getByText(/Estimated execution charges \(1\) \$0\.10\b/)).toBeVisible();
  });

  const closed = await clickAndWaitForPost(closeButton, `${workPath}/close`);
  expect(closed.request().postDataJSON()).toMatchObject({
    company_id: companyId,
    expected_acceptance_id: acceptanceId,
  });
  expect(closed.status(), await closed.text()).toBe(200);
  await expect(workItemButton.getByText("Completed", { exact: true })).toBeVisible();

  const completed = await readActivity();
  expect(completed.work_item).toMatchObject({
    ...runScope,
    owner_agent_id: ownerAgentId,
    status: "completed",
    metadata: {
      acceptance_id: acceptanceId,
      accepted_artifact_id: artifact.artifact_id,
    },
  });
  type ActivityItem = ControlPlaneTimelineItem & { data: { action?: string; detail?: { command?: string } } };
  const activity: ActivityItem[] = completed.activity;
  expect(activity.length).toBeLessThan(activityLimit);
  const auditEvents = activity.filter(({ type }) => type === "audit_event");
  const reviewEvents = auditEvents.filter(({ data }) => data.action?.startsWith("outcome."));
  expect(reviewEvents).toHaveLength(2);
  expect(reviewEvents).toContainEqual(reviewEvent("rejected", rejectionReason, rejectionId));
  expect(reviewEvents).toContainEqual(reviewEvent("accepted", reviewerReason, acceptanceId));

  const approvalRecords = activity.filter(({ type }) => type === "approval");
  const approvalDecisions = auditEvents.filter(({ data }) =>
    data.action === "approval.granted" || data.action === "approval.rejected",
  );
  expect(approvalRecords).toHaveLength(2);
  expect(approvalDecisions).toHaveLength(2);
  for (const [approval, approvedRun, charge] of [
    [failedApproval, failedRun, failedCharge],
    [successfulApproval, run, first],
  ] as const) {
    expect(approvalRecords).toContainEqual(expect.objectContaining({
      type: "approval",
      data: expect.objectContaining({
        ...runScope,
        approval_id: approval.approvalId,
        run_id: approvedRun.run_id,
        source_agent_id: approvedRun.agent_id,
        status: "approved",
        resolved_by: "browser-operator",
        metadata: expect.objectContaining({
          execution_intent_hash: approval.intentHash,
          execution_key: approval.executionKey,
          consumed_execution_id: charge.metadata.execution_id,
        }),
      }),
    }));
    expect(approvalDecisions).toContainEqual(expect.objectContaining({
      type: "audit_event",
      data: expect.objectContaining({
        action: "approval.granted",
        target_type: "approval",
        target_id: approval.approvalId,
        actor_id: "browser-operator",
        work_item_id: workItemId,
      }),
    }));
  }
  const reassignments = auditEvents.filter(({ data }) => data.detail?.command === "reassign");
  expect(reassignments).toHaveLength(2);
  for (const owner of [failingAgentId, ownerAgentId]) {
    expect(reassignments).toContainEqual(expect.objectContaining({
      data: expect.objectContaining({
        company_id: companyId, work_item_id: workItemId, action: "work_item.updated",
        target_type: "work_item", target_id: workItemId, actor_id: "browser-operator",
        detail: expect.objectContaining({ owner_agent_id: owner }),
      }),
    }));
  }
  const closedRunIds = activity.filter(({ type }) => type === "agent_run").map(({ data }) => data.run_id);
  expect(closedRunIds.sort()).toEqual([failedRun.run_id, runId].sort());

  await test.step("read work activity across runs after closure and reload", async () => {
    await page.reload();
    await workItemButton.click();
    const activityTab = page.getByRole("tab", { name: "Work activity", exact: true });
    const panel = page.getByRole("tabpanel", { name: "Work activity", exact: true });
    const entry = (title: string) => panel.getByRole("article").filter({
      has: page.getByRole("heading", { name: title, exact: true }),
    });
    const expectBothRuns = async () => {
      for (const [label, value] of [
        ["Recorded cost across attempts", "$0.12"],
        ["Runs", "2"],
        ["Runs with estimates", "1"],
        ["Runs without cost evidence", "0"],
      ]) {
        const field = panel.getByText(label, { exact: true }).locator("..");
        await expect(field.getByText(value, { exact: true })).toBeVisible();
      }
      for (const [id, status] of [[failedRun.run_id, "Failed"], [runId, "Succeeded"]]) {
        const row = entry("Agent run").filter({ has: page.getByText(id, { exact: true }) });
        await expect(row.getByText(status, { exact: true })).toBeVisible();
      }
    };

    await expect(activityTab).toBeVisible();
    await activityTab.click();
    await expectBothRuns();
    for (const { approvalId } of [failedApproval, successfulApproval]) {
      const approval = entry("Approval granted").filter({ has: page.getByText(approvalId, { exact: true }) });
      await expect(approval.getByText(approvalId, { exact: true })).toBeVisible();
      await expect(approval.getByText("browser-operator", { exact: true })).toBeVisible();
    }
    await expect(entry("Work reassigned").getByText(ownerAgentId, { exact: true })).toBeVisible();
    await expect(entry("Artifact rejected").getByText(rejectionId, { exact: true })).toBeVisible();
    const acceptedEntry = entry("Artifact accepted");
    for (const value of [acceptanceId, artifact.artifact_id, artifact.content_hash, runId, "browser-operator"]) {
      await expect(acceptedEntry.getByText(value, { exact: true })).toBeVisible();
    }
    await expect(entry("Work closed").getByText(acceptanceId, { exact: true })).toBeVisible();
    await expect(panel).not.toContainText(rejectionReason);
    await expect(panel).not.toContainText(reviewerReason);

    await page.getByRole("tab", { name: "Runs", exact: true }).click();
    await page.getByRole("tabpanel", { name: "Runs", exact: true })
      .getByRole("cell", { name: failedRun.run_id, exact: true }).click();
    await activityTab.click();
    await expectBothRuns();
  });

  await test.step("require a new deletion review after a competing access revision", async () => {
    const operatorPath = "/api/operator/control-plane";
    const path = `${operatorPath}/knowledge`;
    const pointer = { company_id: companyId, source_artifact_id: sourceArtifactId };
    const headers = { origin: browserOrigin };
    await page.goto("/en/company");
    await page.getByLabel("Company ID", { exact: true }).fill(companyId);
    await page.getByLabel("Source artifact ID").fill(sourceArtifactId);
    const loadRoles = page.getByRole("button", { name: "Load reader roles", exact: true });
    await expect(loadRoles).toBeEnabled();
    const agentsPath = `${operatorPath}/agents`;
    const rolesResponsePromise = page.waitForResponse((response) => {
      const url = new URL(response.url());
      return response.request().method() === "GET" && url.pathname === agentsPath &&
        url.searchParams.get("company_id") === companyId && url.searchParams.get("limit") === "500";
    });
    await loadRoles.click();
    const rolesResponse = await rolesResponsePromise;
    expect(rolesResponse.status()).toBe(200);
    const { agents } = await rolesResponse.json();
    const readerAgent = agents.find((agent: { agent_id: string }) => agent.agent_id === ownerAgentId);
    expect(readerAgent).toMatchObject({
      company_id: companyId,
      agent_id: ownerAgentId,
      role_id: expect.stringMatching(/\S/),
      display_name: expect.stringMatching(/\S/),
    });
    const roleId = readerAgent.role_id as string;
    const displayName = readerAgent.display_name as string;
    const readerOption = page.locator("label").filter({ has: page.getByText(ownerAgentId, { exact: true }) });
    await expect(readerOption.getByText(displayName, { exact: true })).toBeVisible();
    await expect(readerOption.getByText(roleId, { exact: true })).toBeVisible();
    const readerCheckbox = readerOption.getByRole("checkbox");
    await readerCheckbox.focus();
    await page.keyboard.press("Space");
    await page.keyboard.press("Escape");
    const readers = page.getByLabel("Reader role IDs");
    await expect(readers).toHaveValue(roleId);
    await expect(page.getByLabel("Retention until (optional)", { exact: true })).toBeFocused();
    for (const width of [320, 1280]) {
      await page.setViewportSize({ width, height: 720 });
      const overflow = await readers.evaluate((field) => Math.max(
        field.scrollWidth - field.clientWidth,
        document.documentElement.scrollWidth - document.documentElement.clientWidth,
      ));
      expect.soft(overflow).toBeLessThanOrEqual(1);
    }
    const creation = page.waitForResponse((response) =>
      response.request().method() === "POST" && new URL(response.url()).pathname === path,
    );
    await page.getByRole("button", { name: "Create reference" }).click();
    const created = await creation;
    expect(created.request().postDataJSON()).toMatchObject({ ...pointer, reader_role_ids: [roleId] });
    expect(created.status()).toBe(201);
    const { knowledge_id: id, version, ...createdRecord } = await created.json();
    expect(createdRecord).toMatchObject({ ...pointer, reader_role_ids: [roleId] });
    const record = `${path}/${id}`;
    const companyQuery = `company_id=${encodeURIComponent(companyId)}`;
    await expect(page.getByLabel("Knowledge ID")).toHaveValue(id);
    const read = page.getByRole("button", { name: "Read reference" });
    const review = page.getByRole("checkbox", { name: /I reviewed the owner-only deletion/ });
    const remove = page.getByRole("button", { name: "Delete reference" });
    const knowledge = page.getByLabel("Knowledge record", { exact: true });
    const readRecord = async () => {
      const response = page.waitForResponse((result) =>
        result.request().method() === "GET" && new URL(result.url()).pathname === record,
      );
      await read.click();
      expect((await response).status()).toBe(200);
    };
    await readRecord();
    await expect(knowledge.getByText(sourceArtifactId, { exact: true })).toBeVisible();
    await expect(knowledge.getByText(roleId, { exact: true })).toBeVisible();
    await review.check();
    const revised = await page.request.post(`${record}/publish`, {
      headers,
      data: { ...pointer, reader_role_ids: [], expected_version: version },
    });
    expect(revised.status()).toBe(200);
    const revision = await revised.json();
    expect(revision).toMatchObject({ version: version + 1, reader_role_ids: [] });
    const attemptDelete = async (expectedVersion: number) => {
      const response = page.waitForResponse((result) =>
        result.request().method() === "DELETE" && new URL(result.url()).pathname === record,
      );
      await remove.click();
      const deleted = await response;
      expect(new URL(deleted.url()).searchParams.get("expected_version")).toBe(String(expectedVersion));
      return deleted;
    };
    const staleDeletion = await attemptDelete(version);
    expect(staleDeletion.status()).toBe(409);
    expect((await staleDeletion.json()).detail).toBe("knowledge_version_conflict");
    await expect(review).toHaveCount(0);
    await readRecord();
    await expect(knowledge.getByText("Owner only", { exact: true })).toBeVisible();
    await expect(review).not.toBeChecked();
    await expect(remove).toBeDisabled();
    await review.check();
    const deletion = await attemptDelete(revision.version);
    expect(deletion.status()).toBe(200);
    expect((await deletion.json()).version).toBe(revision.version);
    const hidden = await page.request.get(`${record}?${companyQuery}`);
    expect(hidden.status()).toBe(404);
  });

  await test.step("review edited template permissions before submitting the import", async () => {
    const companyPlaybooks: { roles: { local_key: string; permissions: string[] }[] } = JSON.parse(
      await readFile(resolve(__dirname, "../../docs/examples/company-playbooks-v1.json"), "utf8"),
    );
    const draft = page.getByRole("textbox", { name: "Template JSON" });
    const review = page.getByRole("checkbox", { name: /I reviewed the requested role permissions/ });
    const importButton = page.getByRole("button", { name: "Import reviewed template" });
    await draft.fill(JSON.stringify(companyPlaybooks, null, 2));
    await review.check();
    await expect(importButton).toBeEnabled();

    const editedTemplate = {
      ...companyPlaybooks,
      roles: companyPlaybooks.roles.map((role) =>
        role.local_key === "reporting" ? { ...role, permissions: ["reports:read"] } : role,
      ),
    };
    expect(editedTemplate.roles).not.toEqual(companyPlaybooks.roles);
    const editedDraft = JSON.stringify(editedTemplate, null, 2);
    await draft.fill(editedDraft);
    await expect(review).not.toBeChecked();
    await expect(importButton).toBeDisabled();
    await review.check();

    const path = "/api/operator/control-plane/company-templates/import";
    const response = page.waitForResponse((result) =>
      result.request().method() === "POST" && new URL(result.url()).pathname === path,
    );
    await importButton.click();
    const denied = await response;
    expect(denied.request().postDataJSON()).toEqual({ template: editedTemplate, permissions_reviewed: true });
    expect(denied.status()).toBe(403);
    expect((await denied.json()).detail).toBe("operator_scope_denied");
    await expect(page.getByRole("alert").filter({ hasText: "operator_scope_denied" })).toBeVisible();
    await expect(draft).toHaveValue(editedDraft);
  });

  await test.step("acknowledge the scheduled HTTP wakeup before approval", async () => {
    const operatorPath = "/api/operator/control-plane";
    const approvalsPath = `${operatorPath}/approvals`;
    const companyQuery = `company_id=${encodeURIComponent(companyId)}`;
    const headers = { origin: browserOrigin };
    const agentId = "browser-http-wakeup";
    const costCeiling = "0.125000";
    const role = await page.request.post(`${operatorPath}/agents`, { headers, data: {
      company_id: companyId, agent_id: agentId, display_name: "Browser HTTP wakeup",
      adapter_type: "http", permissions: ["work.execute", "adapter:http", "tool:wakeup"],
      adapter_config: {
        base_url: "http://127.0.0.1:1", heartbeat_enabled: true,
        heartbeat_interval_seconds: 300, max_cost_usd: costCeiling,
      },
      escalation_policy: { approval_required: true },
    } });
    expect(role.status(), await role.text()).toBe(201);
    const tick = await page.request.post(`${operatorPath}/scheduler/heartbeats/run-once`, {
      headers, data: { company_id: companyId },
    });
    expect(tick.status(), await tick.text()).toBe(200);
    expect((await tick.json()).results).toContainEqual(expect.objectContaining({
      agent_id: agentId, error: "execution_approval_required", run_id: null,
    }));
    const pending = await page.request.get(`${approvalsPath}?${companyQuery}&status=pending`);
    expect(pending.status()).toBe(200);
    const review = (await pending.json()).approvals.find((row: { source_agent_id: string }) => row.source_agent_id === agentId);
    expect(review).toMatchObject({ metadata: { heartbeat_review_version: 1, cost_ceiling_usd: costCeiling } });
    const { execution_intent_hash: hash, reviewed_parameters: { scheduled_at: slot } } = review.metadata;
    expect(hash).toMatch(/^[a-f0-9]{64}$/);

    await page.goto("/en/approvals");
    const card = page.getByRole("article").filter({ has: page.getByText(agentId, { exact: true }) });
    await expect(card.getByText(`${costCeiling} (USD)`, { exact: true })).toBeVisible();
    const slotLabel = slot.replace("T", " ").replace(/(?:Z|\+00:00)$/, " UTC");
    await expect(card.getByText(slotLabel, { exact: true })).toBeVisible();
    const approve = card.getByRole("button", { name: "Approve", exact: true });
    await expect(approve).toBeDisabled();
    await card.getByRole("checkbox").check();
    await expect(approve).toBeEnabled();
    const decisionPath = `${approvalsPath}/${review.approval_id}/approve`;
    const [decision] = await Promise.all([
      page.waitForResponse((response) => response.request().method() === "POST" && new URL(response.url()).pathname === decisionPath),
      approve.click(),
    ]);
    expect(decision.status(), await decision.text()).toBe(200);
    const saved = await page.request.get(`${approvalsPath}?${companyQuery}&status=approved`);
    expect(saved.status()).toBe(200);
    expect((await saved.json()).approvals).toContainEqual(expect.objectContaining({
      approval_id: review.approval_id, resolved_by: "browser-operator",
      metadata: expect.objectContaining({ reviewed_intent_hash: hash }),
    }));
  });
});
