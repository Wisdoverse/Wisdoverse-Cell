import { act, fireEvent, render as renderComponent, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { NextIntlClientProvider } from "next-intl";
import type { ReactElement } from "react";
import { toast } from "sonner";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import type { ControlPlaneAgentRun, ControlPlaneArtifact } from "@/entities/control-plane";
import type { ControlPlaneWorkbenchState } from "@/features/control-plane-operations";
import { ApiClientError } from "@/lib/api/client";
import englishMessages from "@/messages/en.json";
import { ControlPlaneWorkbenchPage } from "./control-plane-workbench-page";

vi.unmock("next-intl");

beforeAll(() => {
  Element.prototype.scrollIntoView ??= () => {};
});

const useControlPlaneWorkbenchMock = vi.fn<() => ControlPlaneWorkbenchState>();

vi.mock("@/entities/control-plane", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/entities/control-plane")>();
  return {
    ...actual,
    useControlPlaneOperatingMetrics: vi.fn(() => ({
      data: undefined,
      error: undefined,
      isLoading: false,
    })),
  };
});

vi.mock("@/features/evolution-operations/api/evolution-operations", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/features/evolution-operations/api/evolution-operations")>();
  return {
    ...actual,
    listEvolutionEvaluations: vi.fn().mockResolvedValue({ evaluations: [] }),
  };
});

vi.mock("@/features/control-plane-operations", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/features/control-plane-operations")>();
  return {
    ...actual,
    useControlPlaneWorkbench: () => useControlPlaneWorkbenchMock(),
  };
});

function render(ui: ReactElement, messages = {}) {
  return renderComponent(ui, {
    wrapper: ({ children }) => (
      <NextIntlClientProvider
        locale="en"
        timeZone="UTC"
        messages={messages}
        onError={() => undefined}
        getMessageFallback={({ key }) => key}
      >
        {children}
      </NextIntlClientProvider>
    ),
  });
}

function selectReadyWorkStatus() {
  fireEvent.keyDown(screen.getByRole("combobox", { name: "workStatus" }), { key: "Enter" });
  fireEvent.keyDown(screen.getByRole("option", { name: "statusLabels.ready" }), { key: "Enter" });
}

const workItemStatusTransitions: NonNullable<ControlPlaneWorkbenchState["workItemStatusTransitions"]> = {
  queued: [],
  ready: [],
  running: [],
  blocked: ["ready", "completed"],
  awaiting_approval: [],
  completed: ["ready"],
  failed: [],
  cancelled: [],
};

function buildWorkbenchState(): ControlPlaneWorkbenchState {
  const goal = {
    goal_id: "goal_alpha",
    company_id: "company_1",
    title: "Goal Alpha",
    description: "",
    status: "active" as const,
    parent_goal_id: null,
    owner_agent_id: "pjm-agent",
    owner_user_id: null,
    success_metric: "accepted outcome",
    target_value: 1,
    current_value: 0,
    due_at: null,
    tags: [],
    metadata: {},
    created_at: "2026-05-01T10:00:00Z",
    updated_at: "2026-05-01T10:00:00Z",
  };
  const workItem = {
    work_item_id: "work_alpha",
    company_id: "company_1",
    title: "Work Alpha",
    description: "",
    status: "running" as const,
    priority: "high" as const,
    goal_id: "goal_alpha",
    owner_agent_id: "dev-agent",
    owner_user_id: null,
    source: "manual",
    external_ref: null,
    dependencies: [],
    approval_required: false,
    metadata: {},
    created_at: "2026-05-01T10:05:00Z",
    updated_at: "2026-05-01T10:10:00Z",
  };
  const run = {
    run_id: "run_alpha",
    company_id: "company_1",
    agent_id: "dev-agent",
    status: "succeeded" as const,
    trace_id: "trace_alpha",
    goal_id: "goal_alpha",
    work_item_id: "work_alpha",
    trigger_event_id: null,
    input_event: null,
    output_events: [],
    started_at: "2026-05-01T10:11:00Z",
    completed_at: "2026-05-01T10:12:00Z",
    error_category: null,
    error_message: null,
    last_successful_step: null,
    cost_usd: 0.12,
    input_tokens: 100,
    output_tokens: 50,
    metadata: {},
  };
  const budgetPolicy = {
    budget_id: "budget_alpha",
    company_id: "company_1",
    scope: "agent" as const,
    scope_id: "dev-agent",
    period: "daily" as const,
    limit_usd: 12,
    warning_threshold: 0.8,
    status: "active" as const,
    model_allowlist: ["gpt-5.2"],
    metadata: {},
    created_at: "2026-05-01T10:02:00Z",
    updated_at: "2026-05-01T10:02:00Z",
  };

  return {
    goals: [goal],
    workItems: [workItem],
    runs: [run],
    decisions: [],
    artifacts: [],
    budgetPolicies: [budgetPolicy],
    approvedWork: undefined,
    approvedWorkCanRun: undefined,
    approvals: [
      {
        approval_id: "approval_alpha",
        company_id: "company_1",
        category: "technical" as const,
        status: "pending" as const,
        requested_by: "human:operator",
        source_agent_id: "dev-agent",
        proposed_action: "Deploy risky change",
        reason: "Production path update",
        risk: "Could interrupt users",
        rollback_note: "Revert deployment",
        affected_resources: ["frontend"],
        artifact_links: [],
        run_id: "run_alpha",
        work_item_id: "work_alpha",
        goal_id: "goal_alpha",
        trace_id: "trace_alpha",
        resolved_by: null,
        resolved_at: null,
        expires_at: null,
        metadata: {},
        created_at: "2026-05-01T10:12:00Z",
        updated_at: "2026-05-01T10:12:00Z",
      },
    ],
    budgetUsage: [],
    evolutionProposals: [
      {
        proposal_id: "proposal_alpha",
        company_id: "company_1",
        tier: "L2" as const,
        scope: "control-plane workbench",
        evidence: {},
        expected_benefit: "Operators can review proposed architecture changes",
        risk: "Requires technical approval before rollout",
        approval_state: "pending" as const,
        rollout_state: "proposed" as const,
        approval_id: "approval_alpha",
        metadata: {},
        created_at: "2026-05-01T10:13:00Z",
        updated_at: "2026-05-01T10:13:00Z",
      },
    ],
    workActivity: [],
    workActivityCost: undefined,
    workActivityError: false,
    isWorkActivityLoading: false,
    timeline: [
      {
        type: "agent_run",
        at: "2026-05-01T10:12:00Z",
        data: {
          run_id: "run_alpha",
          status: "succeeded",
        },
      },
    ],
    selectedGoal: goal,
    selectedWorkItem: workItem,
    workItemStatusTransitions: undefined,
    activeRun: run,
    activeGoalId: "goal_alpha",
    activeWorkItemId: "work_alpha",
    activeRunId: "run_alpha",
    selectedRunId: undefined,
    pinActiveGoal: vi.fn(),
    selectGoal: vi.fn(),
    selectWorkItem: vi.fn(),
    selectRun: vi.fn(),
    approveApproval: vi.fn().mockResolvedValue(undefined),
    rejectApproval: vi.fn().mockResolvedValue(undefined),
    createGoal: vi.fn().mockResolvedValue(undefined),
    createWorkItem: vi.fn().mockResolvedValue(undefined),
    updateWorkItemStatus: vi.fn().mockResolvedValue(undefined),
    runWorkItem: vi.fn().mockResolvedValue(undefined),
    retryWorkItem: vi.fn().mockResolvedValue(undefined),
    unconfirmedWorkRequest: undefined,
    reassignWorkItem: vi.fn().mockResolvedValue(undefined),
    blockWorkItem: vi.fn().mockResolvedValue(undefined),
    reviewedAcceptance: undefined,
    closeWorkItem: vi.fn().mockResolvedValue(undefined),
    acceptWorkItemArtifact: vi.fn().mockResolvedValue(undefined),
    workItemAction: undefined,
    workItemError: undefined,
    createBudgetPolicy: vi.fn().mockResolvedValue(undefined),
    updateBudgetPolicy: vi.fn().mockResolvedValue(undefined),
    refresh: vi.fn(),
    summary: {
      goalCount: 1,
      openWorkCount: 1,
      pendingApprovalCount: 0,
      costUsd: "0",
      costIsEstimate: false,
      costMayBePartial: false,
    },
    isLoading: false,
    isEvidenceLoading: false,
    isEvolutionLoading: false,
    error: undefined,
    approvalActionId: undefined,
    goalActionId: undefined,
    workItemActionId: undefined,
    budgetPolicyActionId: undefined,
    isBudgetPolicyLoading: false,
  };
}

function workbenchWithConsumedApproval(status: "ready" | "queued" | "awaiting_approval") {
  const state = buildWorkbenchState();
  const item = state.selectedWorkItem!;
  item.status = status;
  item.approval_required = true;
  state.approvals[0].status = "approved";
  state.approvals[0].metadata = {
    execution_key: "consumed-execution-key",
    consumed_execution_id: "a".repeat(64),
  };
  return state;
}

const sampleReport = {
  synthetic: true,
  metric_classification: "synthetic_sample",
  report_type: "operating_report",
  period: "2026-Q3 sample",
  metrics: {
    recognized_revenue_usd: 125_000,
    operating_expense_usd: 83_000,
    net_operating_income_usd: 42_000,
    open_work_items: 7,
    at_risk_work_items: 2,
  },
};
const secondReport = {
  ...sampleReport,
  period: "2026-Q4 sample",
  metrics: {
    recognized_revenue_usd: 23_450.75,
    operating_expense_usd: 31_000.25,
    net_operating_income_usd: -7_549.5,
    open_work_items: 1_234,
    at_risk_work_items: 0,
  },
};
const reportRegion = { name: "Synthetic operating report" };
const reviewButtons = { name: /^(Accept|Reject) artifact$/ };

function runOutput(output: Record<string, unknown>) {
  return [{ payload: { output } }];
}

function runEvidence(
  run: ControlPlaneAgentRun,
  adapter: "http" | "process" | "codex_local" | "claude_local" = "process",
  fields: Record<string, unknown> = {},
): ControlPlaneArtifact {
  return {
    artifact_id: `art_01nkenpq8000000000_${run.run_id}`,
    artifact_type: "run_walkthrough",
    company_id: run.company_id,
    goal_id: run.goal_id,
    work_item_id: run.work_item_id,
    run_id: run.run_id,
    title: `Run evidence for ${run.run_id}`,
    uri: `artifact://control-plane/runs/${run.run_id}/evidence`,
    content_hash: "a1b2c3d4".repeat(8),
    created_by_agent_id: run.agent_id,
    created_at: run.completed_at ?? run.started_at,
    metadata: { evidence: { run_id: run.run_id, status: run.status, adapter_type: adapter, ...fields } },
  };
}

function reportState(response: Record<string, unknown> = sampleReport) {
  const state = buildWorkbenchState();
  const run = state.runs[0];
  run.cost_usd = 0.02;
  run.output_events = runOutput({ status: "ok", adapter: "process", response });
  state.artifacts = [runEvidence(run)];
  return state;
}

async function openArtifacts(state: ControlPlaneWorkbenchState) {
  const user = userEvent.setup();
  useControlPlaneWorkbenchMock.mockReturnValue(state);
  const view = render(<ControlPlaneWorkbenchPage />, englishMessages);
  await user.click(screen.getByRole("tab", { name: "Artifacts" }));
  return { ...view, user };
}

describe("ControlPlaneWorkbenchPage", () => {
  beforeEach(() => {
    useControlPlaneWorkbenchMock.mockReturnValue(buildWorkbenchState());
  });

  it("shows updated timestamps and fallbacks in the goal and work lists", () => {
    const state = buildWorkbenchState();
    const [goal] = state.goals;
    const [workItem] = state.workItems;
    state.goals.push({ ...goal, goal_id: "goal_beta", title: "Goal Beta", updated_at: "" });
    state.workItems.unshift({ ...workItem, work_item_id: "work_beta", title: "Work Beta", updated_at: "invalid date" });
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const formatter = new Intl.DateTimeFormat("en", {
      month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit",
    });
    const { rerender } = render(<ControlPlaneWorkbenchPage />);

    const expectDate = (name: RegExp, date: string) => {
      const button = screen.getByRole("button", { name });
      expect(within(button).getByText(date)).toBeVisible();
    };

    expectDate(/^Goal Alpha\b/, formatter.format(new Date(goal.updated_at)));
    expectDate(/^Goal Beta\b/, "-");
    expectDate(/^Work Alpha\b/, formatter.format(new Date(workItem.updated_at)));
    expectDate(/^Work Beta\b/, "invalid date");

    goal.updated_at = "2026-06-02T12:15:00Z";
    workItem.updated_at = "2026-06-03T14:30:00Z";
    rerender(<ControlPlaneWorkbenchPage />);

    expectDate(/^Goal Alpha\b/, formatter.format(new Date(goal.updated_at)));
    expectDate(/^Work Alpha\b/, formatter.format(new Date(workItem.updated_at)));
  });

  it("keeps keyboard focus on the selected goal while its work queue loads", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    const beta = { ...state.goals[0], goal_id: "goal_beta", title: "Goal Beta" };
    state.goals.push(beta);
    state.selectedWorkItem!.status = "ready";
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />);
    expect(screen.getByRole("button", { name: "runWork" })).toBeEnabled();

    screen.getByRole("button", { name: /^Goal Alpha\b/ }).focus();
    await user.tab();
    const betaButton = screen.getByRole("button", { name: /^Goal Beta\b/ });
    expect(betaButton).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(state.selectGoal).toHaveBeenCalledExactlyOnceWith(beta.goal_id);

    useControlPlaneWorkbenchMock.mockReturnValue({
      ...state,
      selectedGoal: beta,
      activeGoalId: beta.goal_id,
      selectedWorkItem: undefined,
      runs: [],
      activeRun: undefined,
      activeRunId: undefined,
      isLoading: true,
      isEvidenceLoading: true,
    });
    rerender(<ControlPlaneWorkbenchPage />);

    expect(screen.getByRole("heading", { level: 1, name: beta.title })).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Work Alpha\b/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "runWork" })).not.toBeInTheDocument();
    expect(betaButton).toHaveFocus();
  });

  it("renders goal, work, and timeline lineage from the control-plane hook", async () => {
    const user = userEvent.setup();
    render(<ControlPlaneWorkbenchPage />);

    expect(screen.getAllByText("Goal Alpha").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Work Alpha").length).toBeGreaterThan(0);
    expect(screen.getAllByText("run_alpha").length).toBeGreaterThan(0);
    expect(screen.getAllByText("statusLabels.succeeded").length).toBeGreaterThan(0);
    expect(screen.getByText("control-plane workbench")).toBeInTheDocument();
    expect(screen.getAllByText("statusLabels.pending").length).toBeGreaterThan(0);

    await user.click(screen.getByRole("tab", { name: "runs" }));
    expect(screen.getByRole("cell", { name: "$0.12" })).toBeVisible();
  });

  it.each([
    ["no usage", null, false, false, /No data/],
    ["measured zero", "0", false, false, /(?<!<)\$0\.00(?!\d)/],
    ["measured sub-micro usage", "2.5e-7", false, false, /<\$0\.000001/],
    ["measured near-micro usage", "9.9e-7", false, false, /<\$0\.000001/],
    ["measured minimum usage", "5e-324", false, false, /<\$0\.000001/],
    ["measured micro usage", "0.000001", false, false, /(?<!<)\$0\.000001(?!\d)/],
    ["exactly half a micro above", "0.0001145", false, false, /\$0\.000115(?!\d)/],
    ["just below the floor", "9.99999999999999999e-7", false, false, /<\$0\.000001/],
    ["just below a half micro", "0.000114499999999999999999", false, false, /\$0\.000114(?!\d)/],
    ["beyond binary range", "3.5953862697246314e+308", false, false, /\$3\.5953862697246314e\+308/],
    ["measured fractional usage", "0.025639", false, false, /\$0\.025639(?!\d)/],
    ["estimated partial usage", "0.03", true, true, /\$0\.03.*Estimate.*May be partial/],
  ] as const)("shows %s for the selected run", (_label, costUsd, costIsEstimate, costMayBePartial, expected) => {
    const state = buildWorkbenchState();
    state.summary = { ...state.summary, costUsd, costIsEstimate, costMayBePartial };
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />, englishMessages);
    const metric = screen.getByText("Selected run budget usage", { exact: true }).parentElement;
    expect(metric).toHaveTextContent(expected);
    if (costUsd === null) expect(metric).not.toHaveTextContent(/\$\d/);
  });

  it.each([
    [0, false, "noWorkActivity"],
    [100, false, "workActivityLimit"],
    [1, true, "workActivityError"],
  ] as const)("distinguishes bounded activity from missing evidence (%s entries, error %s)", async (count, error, message) => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.workActivityError = error;
    state.workActivity = Array.from({ length: count }, (_, index) => ({
      type: "agent_run",
      at: "2026-05-01T10:12:00Z",
      data: { run_id: `run_history_${index}`, status: "failed", error: "private runtime detail" },
    }));
    if (count === 100) {
      state.workActivityCost = { run_count: 102, cost_usd: 0.37, estimated_run_count: 3, unmetered_run_count: 2 };
    }
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />, englishMessages);
    await user.click(screen.getByRole("tab", { name: "Work activity" }));
    const panel = screen.getByRole("tabpanel", { name: "Work activity" });
    expect(panel).toHaveTextContent(englishMessages.controlPlane[message].replace("{limit}", "100"));
    expect(panel).not.toHaveTextContent("private runtime detail");
    if (error) expect(panel).not.toHaveTextContent("run_history_0");
    if (count === 100) {
      expect(panel).toHaveTextContent("run_history_99");
      expect(panel).toHaveTextContent("Recorded cost across attempts");
      expect(panel).toHaveTextContent("$0.37");
      expect(panel).toHaveTextContent(/Runs\s*102/);
      expect(panel).toHaveTextContent(/Runs with estimates\s*3/);
      expect(panel).toHaveTextContent(/Runs without cost evidence\s*2/);
    }
  });

  it.each([
    [0, 0, "$0.00"],
    [0, 2, "Unknown"],
    [0.0000001, 1, "<$0.000001"],
  ] as const)("shows %s recorded cost with %s unmetered runs", async (amount, unmeteredRunCount, display) => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.workActivityCost = {
      run_count: 2,
      cost_usd: amount,
      estimated_run_count: 0,
      unmetered_run_count: unmeteredRunCount,
    };
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />, englishMessages);

    await user.click(screen.getByRole("tab", { name: "Work activity" }));

    const panel = screen.getByRole("tabpanel", { name: "Work activity" });
    expect(panel).toHaveTextContent(display);
    expect(panel).toHaveTextContent(new RegExp(`Runs without cost evidence\\s*${unmeteredRunCount}`));
    if (amount === 0 && unmeteredRunCount > 0) expect(panel).not.toHaveTextContent("$0.00");
  });

  it("shows a newly created work item before the first run without displaying private audit fields", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.activeRun = undefined;
    state.runs = [];
    state.workActivity = [{
      type: "audit_event",
      at: "2026-05-01T10:12:00Z",
      data: {
        action: "work_item.created", target_type: "work_item", target_id: "work_alpha",
        detail: { owner_agent_id: "qa-owner", status: "ready", reason: "private handoff" },
      },
    }];
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />, englishMessages);
    await user.click(screen.getByRole("tab", { name: "Work activity" }));
    const panel = screen.getByRole("tabpanel", { name: "Work activity" });
    expect(panel).toHaveTextContent("Work created");
    expect(panel).toHaveTextContent("qa-owner");
    expect(panel).not.toHaveTextContent("private handoff");
    expect(panel).not.toHaveTextContent("Recorded cost across attempts");
  });

  it("exposes durable approval actions from the evidence panel", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    useControlPlaneWorkbenchMock.mockReturnValue(state);

    render(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("tab", { name: "approvals" }));

    expect(screen.getByText("Deploy risky change")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "approve" }));

    expect(state.approveApproval).toHaveBeenCalledWith("approval_alpha");
  });

  it.each(["approve", "reject"] as const)("shows an error when the API denies a manual %s decision", async (action) => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    const decide = action === "approve" ? state.approveApproval : state.rejectApproval;
    vi.mocked(decide).mockRejectedValue(new ApiClientError(403, "approval_denied"));
    vi.mocked(toast.error).mockClear();
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />, englishMessages);
    await user.click(screen.getByRole("tab", { name: "Approvals" }));
    const panel = within(screen.getByRole("tabpanel", { name: "Approvals" }));

    await user.click(panel.getByRole("button", { name: englishMessages.controlPlane[action] }));

    expect(decide).toHaveBeenCalledExactlyOnceWith(state.approvals[0].approval_id);
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(englishMessages.common.error);
  });

  it("shows the reviewed assignment in the Approvals tab and keeps a stale approval rejectable", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    const approval = {
      ...state.approvals[0],
      expires_at: "2030-07-15T14:00:41+00:00",
      metadata: {
        execution_namespace: "work_item_run",
        execution_work_owner: { owner_agent_id: "reviewed-agent", owner_user_id: "reviewed-user" },
        reviewed_adapter_type: "process",
        cost_ceiling_usd: "42.123456",
        reviewed_parameters: { secret: "private runtime input" },
      },
    };
    state.approvals = [approval];
    vi.mocked(state.approveApproval).mockRejectedValue(new ApiClientError(409, "work_item_owner_changed"));
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />, englishMessages);
    await user.click(screen.getByRole("tab", { name: "Approvals" }));
    const panel = within(screen.getByRole("tabpanel", { name: "Approvals" }));

    expect(panel.getByText("Reviewed agent owner ID").nextElementSibling).toHaveTextContent("reviewed-agent");
    expect(panel.getByText("Reviewed human owner ID").nextElementSibling).toHaveTextContent("reviewed-user");
    expect(panel.getByText("Executing agent ID").nextElementSibling).toHaveTextContent(approval.source_agent_id);
    expect(panel.getByText(approval.approval_id)).toBeVisible();
    expect(panel.getByText(approval.company_id)).toBeVisible();
    expect(panel.getByText(approval.work_item_id!)).toBeVisible();
    expect(panel.getByText("process")).toBeVisible();
    expect(panel.getByText("42.123456 (USD)")).toBeVisible();
    expect(panel.getByText("Approval expires").nextElementSibling?.firstChild).toHaveAttribute("datetime", approval.expires_at);
    expect(panel.queryByText("private runtime input")).not.toBeInTheDocument();
    expect(state.approveApproval).not.toHaveBeenCalled();

    await user.click(panel.getByRole("button", { name: "Approve" }));
    expect(state.approveApproval).toHaveBeenCalledExactlyOnceWith(approval.approval_id);
    expect(toast.error).toHaveBeenCalledWith(
      "The work item assignment changed. This approval remains pending. Check the current assignment before you request a new review.",
    );
    await user.click(panel.getByRole("button", { name: "Reject" }));
    expect(state.rejectApproval).toHaveBeenCalledExactlyOnceWith(approval.approval_id);
  });

  it.each([true, false])("shows a safe manual wake summary in the Approvals tab (linked work: %s)", async (linked) => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    const intentHash = "a".repeat(64);
    const artifactLink = "https://example.test/unverified-manual-wake";
    const approval = {
      ...state.approvals[0],
      approval_id: "apr_manual_wake_review",
      proposed_action: "Execute the agent using process",
      work_item_id: linked ? state.approvals[0].work_item_id : null,
      goal_id: linked ? state.approvals[0].goal_id : null,
      artifact_links: [artifactLink],
      expires_at: "2030-07-15T14:00:41+00:00",
      metadata: {
        execution_namespace: "manual_wakeup",
        execution_key: "private-manual-wake-key",
        execution_intent_hash: intentHash,
        reviewed_adapter_type: "process",
        cost_ceiling_usd: "42.123456",
        reviewed_parameters: { note: "private runtime input" },
        ...(linked && {
          execution_work_owner: { owner_agent_id: "reviewed-agent", owner_user_id: "reviewed-user" },
        }),
      },
    };
    state.approvals = [approval];
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />, englishMessages);
    await user.click(screen.getByRole("tab", { name: englishMessages.controlPlane.approvals }));
    const panelElement = screen.getByRole("tabpanel", { name: englishMessages.controlPlane.approvals });
    const panel = within(panelElement);
    const labels = englishMessages.approvals;

    expect(panel.getByText("Manual wake. Check the original request before approving. This summary omits the input.")).toBeVisible();
    for (const [label, value] of [
      [labels.approvalId, approval.approval_id],
      [labels.workItemCompany, approval.company_id],
      [labels.workItemReviewExecutor, approval.source_agent_id],
      [labels.workItemReviewAdapter, "process"],
      [labels.workItemReviewCeiling, "42.123456 (USD)"],
    ] as const) {
      expect(panel.getByText(label).nextElementSibling).toHaveTextContent(value);
    }
    expect(panel.getByText(labels.workItemReviewExpiry).nextElementSibling?.firstChild)
      .toHaveAttribute("datetime", approval.expires_at);
    if (linked) {
      for (const value of [approval.work_item_id!, approval.goal_id!, "reviewed-agent", "reviewed-user"]) {
        expect(panel.getByText(value)).toBeVisible();
      }
    } else {
      for (const label of [labels.workItemId, labels.workItemReviewAgentOwner, labels.workItemReviewUserOwner]) {
        expect(panel.queryByText(label)).not.toBeInTheDocument();
      }
    }
    for (const value of ["private-manual-wake-key", intentHash, "private runtime input", artifactLink]) {
      expect(panelElement).not.toHaveTextContent(value);
    }
    expect(panel.queryAllByRole("link").map((link) => link.getAttribute("href"))).not.toContain(artifactLink);
    expect(state.approveApproval).not.toHaveBeenCalled();

    await user.click(panel.getByRole("button", { name: englishMessages.controlPlane.approve }));
    expect(state.approveApproval).toHaveBeenCalledExactlyOnceWith(approval.approval_id);
    expect(state.runWorkItem).not.toHaveBeenCalled();
  });

  it("lets operators create goals and work items from the workbench", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    useControlPlaneWorkbenchMock.mockReturnValue(state);

    render(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "newGoal" }));
    expect(screen.getByLabelText("ownerAgent")).toHaveValue("pjm-agent");
    fireEvent.change(screen.getByLabelText("goalTitle"), { target: { value: " Goal Beta " } });
    await user.keyboard("{Escape}");
    expect(state.createGoal).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "newGoal" }));
    expect(screen.getByLabelText("goalTitle")).toHaveValue(" Goal Beta ");
    await user.click(screen.getByRole("button", { name: "create" }));

    expect(state.createGoal).toHaveBeenCalledExactlyOnceWith({
      title: "Goal Beta",
      description: "",
      owner_agent_id: "pjm-agent",
    });

    await user.click(screen.getByRole("button", { name: "newWorkItem" }));
    fireEvent.change(screen.getByLabelText("workItemTitle"), { target: { value: "Work Beta" } });
    await user.click(screen.getByRole("button", { name: "create" }));

    expect(vi.mocked(state.createWorkItem).mock.calls).toStrictEqual([[{
      title: "Work Beta",
      description: "",
      owner_agent_id: "dev-agent",
    }]]);
    await user.click(screen.getByRole("button", { name: "newGoal" }));
    expect(screen.getByLabelText("goalTitle")).toHaveValue("");
    expect(screen.getByLabelText("ownerAgent")).toHaveValue("pjm-agent");
  });

  it("opts a new work item into approval and resets the option after creation", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    useControlPlaneWorkbenchMock.mockReturnValue(state);

    render(<ControlPlaneWorkbenchPage />, englishMessages);

    await user.click(screen.getByRole("button", { name: "New Work" }));
    expect(state.pinActiveGoal).toHaveBeenCalledTimes(1);
    expect(state.selectGoal).not.toHaveBeenCalled();
    const label = "Require human approval for all executions";
    const checkbox = screen.getByRole("checkbox", { name: label });
    expect(checkbox).not.toBeChecked();
    await user.click(checkbox);
    await user.type(screen.getByRole("textbox", { name: "Work item title" }), "Review this work");
    await user.click(screen.getByRole("button", { name: "Create" }));

    expect(state.createWorkItem).toHaveBeenCalledExactlyOnceWith({
      title: "Review this work",
      description: "",
      owner_agent_id: "dev-agent",
      approval_required: true,
    });
    await user.click(screen.getByRole("button", { name: "New Work" }));
    expect(screen.getByRole("checkbox", { name: label })).not.toBeChecked();
  });

  describe("create dialogs", () => {
    const dialogs = [
      { kind: "goal", name: "newGoal", titleLabel: "goalTitle", action: "createGoal", owner: "pjm-agent" },
      { kind: "work item", name: "newWorkItem", titleLabel: "workItemTitle", action: "createWorkItem", owner: "dev-agent" },
    ] as const;

    async function openDialog(user: ReturnType<typeof userEvent.setup>, name: string) {
      await user.click(screen.getByRole("button", { name }));
      return within(screen.getByRole("dialog", { name }));
    }

    it("waits for the selected goal before allowing new work", () => {
      const state = buildWorkbenchState();
      useControlPlaneWorkbenchMock.mockReturnValue({ ...state, activeGoalId: "pending", selectedGoal: undefined });
      render(<ControlPlaneWorkbenchPage />);
      expect(screen.getByRole("button", { name: "newWorkItem" })).toBeDisabled();
    });

    it.each(dialogs)("keeps the $kind draft after rejection and clears it after a successful retry", async ({ name, titleLabel, action, owner }) => {
      const state = buildWorkbenchState();
      vi.mocked(toast.success).mockClear();
      const request = vi.mocked(state[action]);
      const detail = "private validation detail";
      request.mockRejectedValueOnce(new ApiClientError(422, detail));
      useControlPlaneWorkbenchMock.mockReturnValue(state);
      const user = userEvent.setup();
      render(<ControlPlaneWorkbenchPage />);

      const dialog = await openDialog(user, name);
      const title = dialog.getByLabelText(titleLabel);
      const description = dialog.getByLabelText("description");
      const agent = dialog.getByLabelText("ownerAgent");
      const approval = dialog.queryByRole("checkbox", { name: "approvalRequired" });
      if (approval) await user.click(approval);
      fireEvent.change(title, { target: { value: " Draft title " } });
      fireEvent.change(description, { target: { value: " Draft details " } });
      fireEvent.change(agent, { target: { value: " qa-agent " } });
      const create = dialog.getByRole("button", { name: "create" });
      await user.click(create);

      expect(dialog.getByRole("alert")).toHaveTextContent(/^createRejected$/);
      expect(toast.success).not.toHaveBeenCalled();
      expect(document.body).not.toHaveTextContent(detail);
      expect(title).toHaveValue(" Draft title ");
      expect(description).toHaveValue(" Draft details ");
      expect(agent).toHaveValue(" qa-agent ");
      if (action === "createWorkItem") expect(approval).toBeChecked();

      await user.click(create);
      const payload = {
        title: "Draft title",
        description: "Draft details",
        owner_agent_id: "qa-agent",
        ...(action === "createWorkItem" && { approval_required: true }),
      };
      expect(request.mock.calls).toStrictEqual([[payload], [payload]]);
      expect(toast.success).toHaveBeenCalledExactlyOnceWith(action === "createWorkItem" ? "workCreated" : "goalCreated");
      expect(screen.queryByRole("dialog")).toBeNull();

      const reopened = await openDialog(user, name);
      expect(reopened.getByLabelText(titleLabel)).toHaveValue("");
      expect(reopened.getByLabelText("description")).toHaveValue("");
      expect(reopened.getByLabelText("ownerAgent")).toHaveValue(owner);
      expect(reopened.queryByRole("alert")).toBeNull();
      if (action === "createWorkItem") {
        expect(reopened.getByRole("checkbox", { name: "approvalRequired" })).not.toBeChecked();
      }
    });

    it.each([
      ...dialogs.map((dialog) => ({ ...dialog, failure: "a network error", error: new TypeError("Failed to fetch") })),
      { ...dialogs[0], failure: "a timeout", error: new ApiClientError(408, "Request timeout") },
      { ...dialogs[1], failure: "a gateway error", error: new ApiClientError(503, "Service unavailable") },
      { ...dialogs[0], failure: "an invalid success body", error: new ApiClientError(201, "Invalid JSON response") },
      { ...dialogs[1], failure: "an invalid receipt", error: new Error("Unconfirmed work item receipt") },
    ])("keeps the $kind draft and blocks resubmission after $failure", async ({ name, titleLabel, action, error }) => {
      const state = buildWorkbenchState();
      const request = vi.mocked(state[action]);
      request.mockRejectedValueOnce(error);
      useControlPlaneWorkbenchMock.mockReturnValue(state);
      const user = userEvent.setup();
      render(<ControlPlaneWorkbenchPage />);

      const dialog = await openDialog(user, name);
      const title = dialog.getByLabelText(titleLabel);
      const approval = dialog.queryByRole("checkbox", { name: "approvalRequired" });
      if (approval) await user.click(approval);
      fireEvent.change(title, { target: { value: "Draft title" } });
      const create = dialog.getByRole<HTMLButtonElement>("button", { name: "create" });
      await user.click(create);

      expect(dialog.getByRole("alert")).toHaveTextContent(/^createUnconfirmed$/);
      expect(title).toBeDisabled();
      expect(dialog.getByLabelText("description")).toBeDisabled();
      expect(dialog.getByLabelText("ownerAgent")).toBeDisabled();
      if (approval) expect(approval).toBeDisabled();
      expect(document.body).not.toHaveTextContent(error.message);
      expect(title).toHaveValue("Draft title");
      if (approval) expect(approval).toBeChecked();
      expect(create).toBeDisabled();
      await user.click(create);
      await act(async () => { create.form!.requestSubmit(); });
      expect(request).toHaveBeenCalledTimes(1);

      await user.click(dialog.getByRole("button", { name: "Close" }));
      const reopened = await openDialog(user, name);
      expect(reopened.getByLabelText(titleLabel)).toHaveValue("");
      expect(reopened.queryByRole("alert")).toBeNull();
      if (approval) expect(reopened.getByRole("checkbox", { name: "approvalRequired" })).not.toBeChecked();
    });

    it.each(dialogs)("locks the $kind draft and submits once while creation is pending", async ({ name, titleLabel, action }) => {
      const state = buildWorkbenchState();
      const request = vi.mocked(state[action]);
      const pending = Promise.withResolvers<void>();
      request.mockReturnValue(pending.promise);
      useControlPlaneWorkbenchMock.mockReturnValue(state);
      const user = userEvent.setup();
      render(<ControlPlaneWorkbenchPage />);

      const dialog = await openDialog(user, name);
      const title = dialog.getByLabelText(titleLabel);
      fireEvent.change(title, { target: { value: "Draft title" } });
      const create = dialog.getByRole<HTMLButtonElement>("button", { name: "create" });
      act(() => {
        fireEvent.submit(create.form!);
        fireEvent.submit(create.form!);
      });

      expect(request).toHaveBeenCalledTimes(1);
      expect(create).toBeDisabled();
      expect(title).toBeDisabled();
      expect(dialog.getByLabelText("description")).toBeDisabled();
      expect(dialog.getByLabelText("ownerAgent")).toBeDisabled();
      if (action === "createWorkItem") {
        expect(dialog.getByRole("checkbox", { name: "approvalRequired" })).toBeDisabled();
      }
      expect(dialog.queryByRole("button", { name: "Close" })).toBeNull();
      await user.keyboard("{Escape}");
      expect(screen.getByRole("dialog", { name })).toBeVisible();
      await act(async () => pending.resolve(undefined));
      expect(screen.queryByRole("dialog")).toBeNull();
    });

    it("clears a closed work item draft when the selected goal changes", async () => {
      const state = buildWorkbenchState();
      const user = userEvent.setup();
      useControlPlaneWorkbenchMock.mockReturnValue(state);
      const { rerender } = render(<ControlPlaneWorkbenchPage />);

      const dialog = await openDialog(user, "newWorkItem");
      fireEvent.change(dialog.getByLabelText("workItemTitle"), { target: { value: "Work for Goal Alpha" } });
      await user.click(dialog.getByRole("checkbox", { name: "approvalRequired" }));
      await user.keyboard("{Escape}");
      expect(screen.queryByRole("dialog")).toBeNull();

      const sameGoal = await openDialog(user, "newWorkItem");
      expect(sameGoal.getByLabelText("workItemTitle")).toHaveValue("Work for Goal Alpha");
      expect(sameGoal.getByRole("checkbox", { name: "approvalRequired" })).toBeChecked();
      await user.keyboard("{Escape}");

      const goal = { ...state.goals[0], goal_id: "goal_beta", title: "Goal Beta" };
      useControlPlaneWorkbenchMock.mockReturnValue({ ...state, goals: [...state.goals, goal], activeGoalId: goal.goal_id, selectedGoal: goal });
      rerender(<ControlPlaneWorkbenchPage />);

      const reopened = await openDialog(user, "newWorkItem");
      expect(reopened.getByLabelText("workItemTitle")).toHaveValue("");
      expect(reopened.getByRole("checkbox", { name: "approvalRequired" })).not.toBeChecked();
      expect(state.createWorkItem).not.toHaveBeenCalled();
    });
  });

  it("keeps Save disabled when an existing agent is cleared", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    useControlPlaneWorkbenchMock.mockReturnValue(state);

    render(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "editWorkItem" }));
    const agent = screen.getByLabelText("ownerAgent");
    const save = screen.getByRole("button", { name: "save" });
    await user.clear(agent);
    expect(save).toBeDisabled();
    await user.type(agent, "  {Enter}");
    expect(save).toBeDisabled();
    expect(state.reassignWorkItem).not.toHaveBeenCalled();
    expect(state.updateWorkItemStatus).not.toHaveBeenCalled();
    await user.type(agent, "qa-agent");
    expect(save).toBeEnabled();
  });

  it.each(["dev-agent", null])("sends only the status for a status edit with agent %s", async (owner) => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.selectedWorkItem!.status = "blocked";
    state.selectedWorkItem!.owner_agent_id = owner;
    state.selectedWorkItem!.owner_user_id = "operator_1";
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "editWorkItem" }));
    selectReadyWorkStatus();
    await user.click(screen.getByRole("button", { name: "save" }));

    expect(vi.mocked(state.updateWorkItemStatus).mock.calls).toStrictEqual([
      ["work_alpha", { company_id: "company_1", status: "ready" }],
    ]);
    expect(state.reassignWorkItem).not.toHaveBeenCalled();
  });

  it.each([
    ["blocked", "ready"],
    ["completed", "ready"],
    ["cancelled", undefined],
  ] as const)("shows the current status and API choices for %s work", async (status, option) => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.selectedWorkItem!.status = status;
    state.workItemStatusTransitions = workItemStatusTransitions;
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "editWorkItem" }));
    const select = screen.getByRole("combobox", { name: "workStatus" });
    expect(select).toHaveTextContent(`statusLabels.${status}`);
    fireEvent.keyDown(select, { key: "Enter" });
    expect(screen.getAllByRole("option")).toHaveLength(option ? 2 : 1);
    expect(screen.getByRole("option", { name: `statusLabels.${status}` })).toBeVisible();
    if (option) expect(screen.getByRole("option", { name: `statusLabels.${option}` })).toBeVisible();
  });

  it("blocks a status draft removed by a list refresh", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.selectedWorkItem!.status = "cancelled";
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "editWorkItem" }));
    selectReadyWorkStatus();
    const owner = screen.getByLabelText("ownerAgent");
    fireEvent.change(owner, { target: { value: "qa-agent" } });
    const save = screen.getByRole<HTMLButtonElement>("button", { name: "save" });
    expect(save).toBeEnabled();

    useControlPlaneWorkbenchMock.mockReturnValue({ ...state, workItemStatusTransitions });
    rerender(<ControlPlaneWorkbenchPage />);

    expect(owner).toHaveValue("qa-agent");
    expect(save).toBeDisabled();
    fireEvent.submit(save.form!);
    expect(state.updateWorkItemStatus).not.toHaveBeenCalled();
    expect(state.reassignWorkItem).not.toHaveBeenCalled();

    fireEvent.keyDown(screen.getByRole("combobox", { name: "workStatus" }), { key: "Enter" });
    expect(screen.getAllByRole("option")).toHaveLength(1);
    fireEvent.keyDown(screen.getByRole("option", { name: "statusLabels.cancelled" }), { key: "Enter" });
    expect(save).toBeEnabled();
    await user.click(save);

    expect(state.reassignWorkItem).toHaveBeenCalledExactlyOnceWith("work_alpha", {
      company_id: "company_1",
      owner_agent_id: "qa-agent",
      actor_id: "human:operator",
    });
    expect(state.updateWorkItemStatus).not.toHaveBeenCalled();
  });

  it("saves the status and agent in one update without copying the user owner", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.selectedWorkItem!.status = "blocked";
    state.selectedWorkItem!.owner_user_id = "operator_1";
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "editWorkItem" }));
    selectReadyWorkStatus();
    const owner = screen.getByLabelText("ownerAgent");
    await user.clear(owner);
    await user.type(owner, " qa-agent ");
    await user.click(screen.getByRole("button", { name: "save" }));

    expect(vi.mocked(state.updateWorkItemStatus).mock.calls).toStrictEqual([
      ["work_alpha", { company_id: "company_1", status: "ready", owner_agent_id: "qa-agent" }],
    ]);
    expect(state.reassignWorkItem).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it.each([
    ["a combined edit", true],
    ["an owner-only edit", false],
  ] as const)("keeps the draft and allows retry after rejecting %s", async (_label, changeStatus) => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.selectedWorkItem!.status = changeStatus ? "blocked" : "cancelled";
    state.workItemStatusTransitions = workItemStatusTransitions;
    const pending = Promise.withResolvers<never>();
    const saveRequest = vi.mocked(changeStatus ? state.updateWorkItemStatus : state.reassignWorkItem);
    saveRequest.mockReturnValueOnce(pending.promise);
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const message = "Check the changes and try again.";
    render(<ControlPlaneWorkbenchPage />, { controlPlane: { workItemSaveFailed: message } });

    await user.click(screen.getByRole("button", { name: "editWorkItem" }));
    if (changeStatus) selectReadyWorkStatus();
    const dialog = within(screen.getByRole("dialog"));
    const owner = dialog.getByLabelText("ownerAgent");
    await user.clear(owner);
    await user.type(owner, "qa-agent");
    const save = dialog.getByRole<HTMLButtonElement>("button", { name: "save" });
    await user.click(save);
    const otherRequest = changeStatus ? state.reassignWorkItem : state.updateWorkItemStatus;
    expect(otherRequest).not.toHaveBeenCalled();
    expect(save).toBeDisabled();
    fireEvent.submit(save.form!);
    expect(saveRequest).toHaveBeenCalledTimes(1);

    await act(async () => pending.reject(new Error("private API error detail")));
    expect(dialog.getByRole("alert")).toHaveTextContent(message);
    expect(document.body).not.toHaveTextContent("private API error detail");
    expect(owner).toHaveValue("qa-agent");
    expect(dialog.getByRole("combobox", { name: "workStatus" })).toHaveTextContent(
      changeStatus ? "statusLabels.ready" : "statusLabels.cancelled",
    );
    expect(save).toBeEnabled();

    await user.click(save);
    expect(saveRequest).toHaveBeenCalledTimes(2);
    expect(otherRequest).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it.each([
    ["the agent owner", { owner_agent_id: "new-agent" }],
    ["the user owner", { owner_user_id: "operator_2" }],
    ["the status", { status: "failed" }],
    ["the work item", { work_item_id: "work_beta" }],
    ["the company", { company_id: "company_2" }],
  ] as const)("discards the open Edit draft when %s changes", async (_label, change) => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.selectedWorkItem!.status = "blocked";
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "editWorkItem" }));
    selectReadyWorkStatus();
    await user.clear(screen.getByLabelText("ownerAgent"));
    await user.type(screen.getByLabelText("ownerAgent"), "draft-agent");

    const nextItem = { ...state.selectedWorkItem!, ...change };
    useControlPlaneWorkbenchMock.mockReturnValue({
      ...state,
      selectedWorkItem: nextItem,
      workItems: [nextItem],
      activeWorkItemId: nextItem.work_item_id,
    });
    rerender(<ControlPlaneWorkbenchPage />);

    const dialog = screen.queryByRole("dialog");
    if (dialog) {
      await user.click(within(dialog).getByRole("button", { name: "save" }));
    }
    expect(state.reassignWorkItem).not.toHaveBeenCalled();
    expect(state.updateWorkItemStatus).not.toHaveBeenCalled();

    if (!screen.queryByRole("dialog")) {
      await user.click(screen.getByRole("button", { name: "editWorkItem" }));
    }
    expect(screen.getByLabelText("ownerAgent")).toHaveValue(nextItem.owner_agent_id);
    expect(screen.getByRole("combobox", { name: "workStatus" })).toHaveTextContent(`statusLabels.${nextItem.status}`);
  });

  it.each([
    ["same company and work item", "company_1", "work_alpha", true],
    ["same company and different work item", "company_1", "work_beta", false],
    ["different company and same work item", "company_2", "work_alpha", false],
    ["different company and work item", "company_2", "work_beta", false],
  ] as const)("scopes an unsent blocking reason to the selected company and work item (%s)", async (_scope, companyId, workItemId, keepsDraft) => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />, englishMessages);
    const draftReason = "No key";
    await user.type(screen.getByRole("textbox", { name: "Reason for blocking" }), draftReason);

    const nextState = buildWorkbenchState();
    Object.assign(nextState.selectedWorkItem!, { company_id: companyId, work_item_id: workItemId });
    nextState.activeWorkItemId = workItemId;
    useControlPlaneWorkbenchMock.mockReturnValue(nextState);
    rerender(<ControlPlaneWorkbenchPage />);

    const reason = screen.getByRole("textbox", { name: "Reason for blocking" });
    const block = screen.getByRole("button", { name: "Block work" });
    const submittedReason = keepsDraft ? draftReason : "No doc";
    expect(reason).toHaveValue(keepsDraft ? draftReason : "");
    if (!keepsDraft) {
      expect(block).toBeDisabled();
      await user.click(block);
      expect(nextState.blockWorkItem).not.toHaveBeenCalled();
      await user.type(reason, submittedReason);
    }

    expect(block).toBeEnabled();
    await user.click(block);
    expect(nextState.blockWorkItem).toHaveBeenCalledExactlyOnceWith(workItemId, {
      company_id: companyId,
      reason: submittedReason,
      actor_id: "human:operator",
    });
    expect(state.blockWorkItem).not.toHaveBeenCalled();
  });

  it("runs ready work and retries failed work with operator attribution", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.selectedWorkItem!.status = "ready";
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);
    await user.click(screen.getByRole("button", { name: "runWork" }));
    expect(state.runWorkItem).toHaveBeenCalledWith("work_alpha", { company_id: "company_1", actor_id: "human:operator" }, undefined);

    state.selectedWorkItem!.status = "failed";
    render(<ControlPlaneWorkbenchPage />);
    await user.click(screen.getByRole("button", { name: "retryWork" }));
    expect(state.retryWorkItem).toHaveBeenCalledWith("work_alpha", { company_id: "company_1", actor_id: "human:operator" });
  });

  it.each([
    ["run", "blocked"],
    ["run", "failed"],
    ["run", "ready"],
    ["retry", "failed"],
    ["retry", "blocked"],
  ] as const)("resends an unconfirmed %s only on request when work is %s", async (action, status) => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.selectedWorkItem!.status = status;
    state.unconfirmedWorkRequest = action;
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />, englishMessages);
    const recovery = screen.getByRole("button", { name: "Resend original request" });

    expect(recovery).toHaveAccessibleDescription(
      "The result is unknown. If the original request never arrived, resending it may start an execution.",
    );
    expect(screen.queryByRole("button", { name: "Run work" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry failed run" })).not.toBeInTheDocument();
    expect(state.runWorkItem).not.toHaveBeenCalled();
    expect(state.retryWorkItem).not.toHaveBeenCalled();

    state.workItemAction = "work_alpha";
    rerender(<ControlPlaneWorkbenchPage />);
    expect(recovery).toBeDisabled();
    state.workItemAction = undefined;
    rerender(<ControlPlaneWorkbenchPage />);
    await user.click(recovery);

    const payload = { company_id: "company_1", actor_id: "human:operator" };
    if (action === "run") {
      expect(state.runWorkItem).toHaveBeenCalledExactlyOnceWith("work_alpha", payload, undefined);
      expect(state.retryWorkItem).not.toHaveBeenCalled();
    } else {
      expect(state.retryWorkItem).toHaveBeenCalledExactlyOnceWith("work_alpha", payload);
      expect(state.runWorkItem).not.toHaveBeenCalled();
    }
  });

  it("keeps recovery hidden while work awaits approval for its current owners", () => {
    const state = buildWorkbenchState();
    state.unconfirmedWorkRequest = "run";
    Object.assign(state.selectedWorkItem!, { status: "awaiting_approval", owner_user_id: "current-user" });
    Object.assign(state.approvals[0], {
      status: "approved",
      metadata: {
        execution_key: "previous-execution-key",
        execution_work_owner: { owner_agent_id: "dev-agent", owner_user_id: "previous-user" },
      },
    });
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);

    expect(screen.getByText("approvalRequiredState")).toBeVisible();
    expect(screen.queryByRole("button", { name: "recoverWorkRequest" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "runWork" })).not.toBeInTheDocument();
    expect(state.runWorkItem).not.toHaveBeenCalled();
  });

  it("resends an awaiting-approval request only after the current owners' intent is approved", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.unconfirmedWorkRequest = "run";
    state.selectedWorkItem!.status = "awaiting_approval";
    state.approvals[0].metadata = { execution_key: "original-approved-key" };
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />);

    expect(screen.queryByRole("button", { name: "recoverWorkRequest" })).not.toBeInTheDocument();
    state.approvals[0].status = "approved";
    rerender(<ControlPlaneWorkbenchPage />);
    expect(screen.queryByRole("button", { name: "runWork" })).not.toBeInTheDocument();
    expect(state.runWorkItem).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "recoverWorkRequest" }));
    expect(state.runWorkItem).toHaveBeenCalledExactlyOnceWith("work_alpha", {
      company_id: "company_1", actor_id: "human:operator",
    }, "original-approved-key");
  });

  it.each(["completed", "cancelled"] as const)("hides recovery for %s work", (status) => {
    const state = buildWorkbenchState();
    state.selectedWorkItem!.status = status;
    state.unconfirmedWorkRequest = "run";
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);

    expect(screen.queryByRole("button", { name: "recoverWorkRequest" })).not.toBeInTheDocument();
    expect(state.runWorkItem).not.toHaveBeenCalled();
  });

  it("shows a translated message when ownership changes during execution", () => {
    const state = buildWorkbenchState();
    state.workItemError = "work_item_owner_changed";
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const message = "Work ownership changed. Review the current owner.";
    render(<ControlPlaneWorkbenchPage />, { controlPlane: { workOwnerChanged: message } });

    expect(screen.getByRole("alert")).toHaveTextContent(message);
    expect(screen.getByRole("alert")).not.toHaveTextContent("work_item_owner_changed");
  });

  it("hides Close without usable acceptance metadata and shows action errors", () => {
    const state = buildWorkbenchState();
    state.workItemError = "approval_required";
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />);
    const closeButton = () => screen.queryByRole("button", { name: "closeWork" });
    expect(screen.getByRole("alert")).toHaveTextContent("approval_required");
    expect(closeButton()).not.toBeInTheDocument();

    for (const acceptance of [{}, { acceptance_id: "" }, { acceptance_id: "  " }, { acceptance_id: 123 }]) {
      const refreshed = buildWorkbenchState();
      refreshed.selectedWorkItem!.metadata = { accepted_artifact_id: "artifact_alpha", ...acceptance };
      useControlPlaneWorkbenchMock.mockReturnValue(refreshed);
      rerender(<ControlPlaneWorkbenchPage />);
      expect(closeButton()).not.toBeInTheDocument();
    }
  });

  it("requires a fresh confirmation if the loaded receipt changes on the same artifact", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.selectedWorkItem!.metadata = {
      accepted_artifact_id: "artifact_alpha",
      acceptance_id: "acc_79c5cc16c3914a97872cef667326717a",
    };
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />, englishMessages);
    const close = () => screen.getByRole("button", { name: "Close accepted work" });
    const confirmation = () => screen.getByRole("checkbox", { name: /I checked acceptance .* for artifact artifact_alpha/ });
    expect(close()).toBeDisabled();
    expect(confirmation()).toHaveAccessibleName(/acc_79c5cc16/);
    await user.click(confirmation());
    expect(close()).toBeEnabled();

    const acceptanceId = "acc_91feaf26930b4c91a93d7e723ae13c11";
    const refreshed = buildWorkbenchState();
    refreshed.selectedWorkItem!.metadata = { ...state.selectedWorkItem!.metadata, acceptance_id: acceptanceId };
    useControlPlaneWorkbenchMock.mockReturnValue(refreshed);
    rerender(<ControlPlaneWorkbenchPage />);

    expect(confirmation()).toHaveAccessibleName(new RegExp(acceptanceId));
    expect(confirmation()).not.toBeChecked();
    expect(close()).toBeDisabled();
    await user.click(close());
    expect(refreshed.closeWorkItem).not.toHaveBeenCalled();
    await user.click(confirmation());
    await user.click(close());
    expect(refreshed.closeWorkItem).toHaveBeenCalledWith("work_alpha", expect.objectContaining({
      company_id: "company_1",
      expected_acceptance_id: acceptanceId,
    }));
  });

  it("clears the draft when the same artifact ID has a new hash and report", async () => {
    const state = reportState();
    const { user, rerender } = await openArtifacts(state);
    await user.type(screen.getByRole("textbox", { name: "Reviewer reason" }), "First sample checked");
    expect(screen.getByRole("button", { name: "Accept artifact" })).toBeEnabled();

    const [artifact] = state.artifacts;
    state.artifacts = [{ ...artifact, content_hash: "f9e8d7c6".repeat(8) }];
    const run = {
      ...state.runs[0],
      output_events: runOutput({ status: "ok", adapter: "process", response: secondReport }),
    };
    state.activeRun = run;
    state.runs = [run];
    rerender(<ControlPlaneWorkbenchPage />);

    const report = screen.getByRole("region", reportRegion);
    expect(report).toHaveTextContent("2026-Q4 sample");
    expect(report).toHaveTextContent(/Recognized revenue\s*:?\s*\$23,450\.75/);
    expect(report).toHaveTextContent(/Operating expenses\s*:?\s*\$31,000\.25/);
    expect(report).toHaveTextContent(/Net operating income\s*:?\s*-\$7,549\.50/);
    expect(report).toHaveTextContent(/Open work items\s*:?\s*1,234(?![\d.,])/);
    expect(report).toHaveTextContent(/At-risk work items\s*:?\s*0(?![\d.,])/);
    expect(screen.getByText(state.artifacts[0].content_hash!, { exact: true })).toBeVisible();
    expect(screen.getByRole("textbox", { name: "Reviewer reason" })).toHaveValue("");
    for (const button of screen.getAllByRole("button", reviewButtons)) expect(button).toBeDisabled();
  });

  it("keeps an older successful report inspectable and clears the draft across run selection", async () => {
    const state = reportState(secondReport);
    const [latest] = state.runs;
    const [latestArtifact] = state.artifacts;
    const summary = "Synthetic operating report generated by the local fixture executor.";
    const reference = "artifact://reports/sample-q3";
    const older = {
      ...latest,
      run_id: "run_older",
      started_at: "2026-05-01T10:06:00Z",
      completed_at: "2026-05-01T10:07:00Z",
      output_events: runOutput({
        status: "ok", adapter: "process", cost_usd: 0.02, cost_is_estimate: false,
        response: sampleReport, summary, artifact_references: [reference],
      }),
    };
    const olderArtifact = {
      ...runEvidence(older, "process", { output_summary: summary }),
      content_hash: "d5e6f7a8".repeat(8),
    };
    state.runs = [latest, older];
    const { user, rerender } = await openArtifacts(state);
    await user.type(screen.getByRole("textbox", { name: "Reviewer reason" }), "Latest sample checked");

    Object.assign(state, {
      activeRun: older, activeRunId: older.run_id, selectedRunId: older.run_id, artifacts: [olderArtifact],
    });
    rerender(<ControlPlaneWorkbenchPage />);
    const report = screen.getByRole("region", reportRegion);
    expect(report).toHaveTextContent("2026-Q3 sample");
    expect(screen.getByText(olderArtifact.artifact_id, { exact: true })).toBeVisible();
    expect(screen.queryByRole("textbox", { name: "Reviewer reason" })).not.toBeInTheDocument();
    expect(screen.queryAllByRole("button", reviewButtons)).toHaveLength(0);
    const panel = screen.getByRole("tabpanel", { name: "Artifacts" });
    expect(panel).not.toHaveTextContent(summary);
    await user.click(within(panel).getByRole("button", { name: "Show summary" }));
    expect(within(panel).getByText(summary, { exact: true })).toBeVisible();
    const referenceText = within(panel).getByText(reference, { exact: true });
    expect(referenceText).toBeVisible();
    expect(referenceText.closest("a, button, [role='link'], [role='button']")).toBeNull();
    expect(screen.getByRole("region", reportRegion)).toBeVisible();

    Object.assign(state, {
      activeRun: latest, activeRunId: latest.run_id, selectedRunId: latest.run_id, artifacts: [latestArtifact],
    });
    rerender(<ControlPlaneWorkbenchPage />);
    expect(screen.getByRole("textbox", { name: "Reviewer reason" })).toHaveValue("");
  });

  it.each([
    ["a string metric", { metrics: { ...sampleReport.metrics, recognized_revenue_usd: "125000" } }],
    ["an unknown report type", { report_type: "other" }],
    ["no synthetic flag", { synthetic: undefined }],
    ["no synthetic classification", { metric_classification: undefined }],
  ] as const)("does not show operating figures with %s", async (_label, fields) => {
    const response = Object.fromEntries(Object.entries({ ...sampleReport, ...fields }).filter(([, value]) => value !== undefined));
    await openArtifacts(reportState(response));
    expect(screen.queryByRole("region", reportRegion)).not.toBeInTheDocument();
    expect(screen.getByRole("tabpanel", { name: "Artifacts" })).not.toHaveTextContent(/\$(?:125,000|83,000|42,000)\.00/);
  });

  const nativeBinding = { metadata: { native_delivery_run_id: "run_other" } };
  const previewConflicts: {
    conflict: string;
    evidence?: Record<string, unknown>;
    payload?: Record<string, unknown>;
    work?: Partial<NonNullable<ControlPlaneWorkbenchState["selectedWorkItem"]>>;
    output?: Record<string, unknown>;
    runAdapter?: string;
  }[] = [
    { conflict: "another company in the evidence", evidence: { company_id: "company_other" } },
    { conflict: "another agent in the evidence", evidence: { agent_id: "agent_other" } },
    { conflict: "another work item in the completion payload", payload: { work_item_id: "work_other" } },
    { conflict: "another goal on the work item", work: { goal_id: "goal_other" } },
    { conflict: "an adapter mismatch", evidence: { adapter_type: "http" } },
    {
      conflict: "conflicting named local adapters",
      evidence: { adapter_type: "codex_local" },
      runAdapter: "claude_local",
      output: { response: { total: 7 } },
    },
    { conflict: "a failed output with a sample response", output: { status: "failed" } },
    { conflict: "a synthetic report bound to another run", work: nativeBinding },
    {
      conflict: "ordinary process evidence bound to another run",
      work: nativeBinding,
      output: { response: { total: 7 } },
    },
  ];

  it.each(previewConflicts)("hides both previews with $conflict", async ({ evidence, payload, work, output, runAdapter }) => {
    const state = buildWorkbenchState();
    const [run] = state.runs;
    Object.assign(state.selectedWorkItem!, work);
    const artifact = runEvidence(run, "process", evidence);
    state.artifacts = [artifact];
    if (runAdapter) run.metadata = { adapter_type: runAdapter };
    run.output_events = [{ payload: {
      run_id: run.run_id,
      status: run.status,
      ...payload,
      output: { status: "ok", adapter: "process", cost_is_estimate: false, response: sampleReport, ...output },
    } }];

    await openArtifacts(state);
    expect(screen.getByText(artifact.title)).toBeVisible();
    expect(screen.queryByRole("region", reportRegion)).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Executor evidence" })).not.toBeInTheDocument();
  });

  it.each([
    ["another company", { company_id: "company_other" }],
    ["another work item", { work_item_id: "work_other" }],
    ["another run", { run_id: "run_other" }],
    ["failed evidence", { metadata: { evidence: { run_id: "run_alpha", status: "failed" } } }],
    ["no hash", { content_hash: null }],
  ] as const)("offers no review for an artifact with %s", async (_label, overrides) => {
    const state = reportState();
    state.artifacts = [{ ...state.artifacts[0], ...overrides }];
    await openArtifacts(state);
    expect(screen.queryByRole("textbox", { name: "Reviewer reason" })).not.toBeInTheDocument();
    expect(screen.queryAllByRole("button", reviewButtons)).toHaveLength(0);
  });

  it.each([
    ["failed", false],
    ["failed", true],
    ["cancelled", false],
    ["cancelled", true],
  ] as const)("keeps evidence read-only for %s work (prior receipt %s)", async (status, hasReceipt) => {
    const state = reportState();
    const [artifact] = state.artifacts;
    state.selectedWorkItem!.status = status;
    if (hasReceipt) {
      state.selectedWorkItem!.metadata = {
        acceptance_id: "acc_79c5cc16c3914a97872cef667326717a",
        accepted_artifact_id: artifact.artifact_id,
      };
    }
    await openArtifacts(state);

    expect(screen.getByText(artifact.title)).toBeVisible();
    expect(screen.getByRole("region", reportRegion)).toBeVisible();
    expect(screen.queryAllByRole("button", { name: "Retry failed run" })).toHaveLength(status === "failed" ? 1 : 0);
    expect.soft(screen.queryAllByRole("button", reviewButtons)).toHaveLength(0);
    expect.soft(screen.queryByRole("textbox", { name: "Reviewer reason" })).not.toBeInTheDocument();
    expect.soft(screen.queryByRole("button", { name: "Close accepted work" })).not.toBeInTheDocument();
    expect.soft(screen.queryByRole("button", { name: "Block work" })).not.toBeInTheDocument();
    expect.soft(screen.queryByRole("textbox", { name: "Reason for blocking" })).not.toBeInTheDocument();
  });

  it("keeps the failed run diagnostic inspectable without review", async () => {
    const state = buildWorkbenchState();
    const run = state.runs[0];
    run.status = "failed";
    run.output_events = runOutput({ status: "failed", adapter: "process" });
    const artifact = runEvidence(run);
    state.artifacts = [artifact];
    await openArtifacts(state);
    expect(screen.getByText(artifact.title)).toBeVisible();
    expect(screen.getByText(artifact.content_hash!, { exact: true })).toBeVisible();
    expect(screen.queryByRole("region", reportRegion)).not.toBeInTheDocument();
    expect(screen.queryAllByRole("button", reviewButtons)).toHaveLength(0);
  });

  it("preserves review of legacy process output and hides its raw streams", async () => {
    const state = buildWorkbenchState();
    const [run] = state.runs;
    const summary = "private-executor-last-line";
    run.output_events = runOutput({
      status: "ok", adapter: "process", exit_code: 0,
      stdout: `private-executor-stdout\n${summary}\n`, stderr: "private-executor-stderr", summary,
    });
    state.artifacts = [runEvidence(run, "process", { output_summary: summary })];
    const { user } = await openArtifacts(state);
    expect(screen.queryByRole("region", { name: "Executor evidence" })).not.toBeInTheDocument();
    expect(screen.getByText("Inspect the original artifact before accepting it.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Show summary" })).not.toBeInTheDocument();
    expect(screen.getByRole("tabpanel", { name: "Artifacts" })).not.toHaveTextContent(/private-executor-/);
    await user.type(screen.getByRole("textbox", { name: "Reviewer reason" }), "Reviewed work output");
    expect(screen.getByRole("button", { name: "Accept artifact" })).toBeEnabled();
  });

  it.each(["http", "process", "codex_local", "claude_local"] as const)("shows %s executor evidence before review and resets summary visibility", async (adapterType) => {
    const state = buildWorkbenchState();
    const [run] = state.runs;
    const summary = "Inventory reconciliation completed.";
    const reference = "artifact://reports/r-1";
    const externalUrl = "https://example.test/reports/r-1";
    const privateOutput = /example\.test|nested_sample|raw_output|executor_receipt|private-|420,?171/;
    const output = {
      status: "ok", adapter: adapterType === "http" ? "http" : "process", cost_usd: 0.02, cost_is_estimate: false, summary,
      stdout: "private-stdout", stderr: "private-stderr",
      artifact_references: [reference, externalUrl],
      response: {
        discrepancies: 0,
        total: 0,
        nested_sample: { discrepancies: 420171, detail: "private-nested" },
        raw_output: "private-raw",
        executor_receipt: { id: "private-receipt" },
        logs: ["private-log"],
      },
    };
    run.output_events = [{ payload: { run_id: run.run_id, status: run.status, output } }];
    const artifact = runEvidence(run, adapterType);
    state.artifacts = [artifact];

    const { user, rerender } = await openArtifacts(state);
    const panel = screen.getByRole("tabpanel", { name: "Artifacts" });
    const evidence = screen.getByRole("region", { name: "Executor evidence" });
    const reason = screen.getByRole("textbox", { name: "Reviewer reason" });
    expect(screen.queryByRole("region", reportRegion)).not.toBeInTheDocument();
    expect(evidence.compareDocumentPosition(reason)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(evidence).toHaveTextContent(/Discrepancies\s*:?\s*0(?![\d.,])/i);
    expect(evidence).toHaveTextContent(/Total\s*:?\s*0(?![\d.,])/i);
    const referenceText = screen.getByText(reference, { exact: true });
    expect(evidence).toContainElement(referenceText);
    expect(referenceText).toBeVisible();
    expect(referenceText.closest("a, button, [role='link'], [role='button']")).toBeNull();
    expect(panel).not.toHaveTextContent(privateOutput);
    expect(panel.querySelector('[href*="example.test"]')).toBeNull();
    expect(panel).not.toHaveTextContent(summary);
    await user.type(reason, "Reviewed work output");
    expect(screen.getByRole("button", { name: "Accept artifact" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Reject artifact" })).toBeEnabled();
    expect(panel).not.toHaveTextContent(summary);
    await user.click(screen.getByRole("button", { name: "Show summary" }));
    expect(within(evidence).getByText(summary, { exact: true })).toBeVisible();
    expect(panel).not.toHaveTextContent(privateOutput);
    expect(panel.querySelector('[href*="example.test"]')).toBeNull();

    const newHash = "f9e8d7c6".repeat(8);
    state.artifacts = [{ ...artifact, content_hash: newHash }];
    run.metadata = { adapter_type: adapterType };
    rerender(<ControlPlaneWorkbenchPage />);
    expect(panel).not.toHaveTextContent(summary);
    await user.click(screen.getByRole("button", { name: "Show summary" }));
    expect(screen.getByRole("region", { name: "Executor evidence" })).toHaveTextContent(summary);

    const nextRun = { ...run, run_id: "run_next" };
    nextRun.output_events = [{ payload: { run_id: nextRun.run_id, status: nextRun.status, output } }];
    Object.assign(state, {
      activeRun: nextRun, activeRunId: nextRun.run_id, selectedRunId: nextRun.run_id, runs: [nextRun, run],
      artifacts: [{ ...runEvidence(nextRun, adapterType), content_hash: newHash }],
    });
    rerender(<ControlPlaneWorkbenchPage />);
    expect(panel).not.toHaveTextContent(summary);
    expect(screen.getByRole("button", { name: "Show summary" })).toBeVisible();

    state.artifacts = [artifact];
    rerender(<ControlPlaneWorkbenchPage />);
    expect(screen.queryByRole("region", { name: "Executor evidence" })).not.toBeInTheDocument();

    const recorded = { ...run, output_events: runOutput({ status: "recorded", adapter: "builtin" }) };
    state.activeRun = recorded;
    state.activeRunId = recorded.run_id;
    state.selectedRunId = recorded.run_id;
    state.runs = [recorded];
    rerender(<ControlPlaneWorkbenchPage />);
    expect(screen.queryByRole("region", { name: "Executor evidence" })).not.toBeInTheDocument();
    expect(screen.queryAllByRole("button", reviewButtons)).toHaveLength(0);
  });

  it.each([
    ["empty output", {}, false],
    ["a summary", { summary: "Review complete" }, true],
    ["a zero result", { response: { total: 0 } }, true],
    ["a reference", { artifact_references: ["artifact://report"] }, true],
  ] as const)("allows rejection of %s and requires evidence for acceptance", async (_label, fields, accepts) => {
    const state = reportState();
    state.runs[0].output_events = runOutput({
      status: "ok", adapter: "http", summary: " ", response: {}, artifact_references: [], ...fields,
    });
    const { user } = await openArtifacts(state);
    await user.type(screen.getByRole("textbox", { name: "Reviewer reason" }), "Reviewed");
    expect(screen.getByRole("button", { name: "Reject artifact" })).toBeEnabled();
    expect(screen.queryAllByRole("button", { name: "Accept artifact" })).toHaveLength(Number(accepts));
  });

  it("offers native delivery acceptance only for the bound artifact", async () => {
    const state = buildWorkbenchState();
    const run = state.runs[0];
    run.agent_id = "pjm-agent";
    run.output_events = runOutput({ status: "delivered", summary: "Child delivery verified" });
    const artifact = runEvidence(run);
    artifact.metadata = { evidence: {
      run_id: run.run_id, status: "succeeded", trigger: "native_parent_delivery",
      input_payload_hash: "2".repeat(64), output_payload_hash: "3".repeat(64),
    } };
    state.selectedWorkItem!.metadata = { native_delivery_run_id: run.run_id };
    run.metadata = { native_delivery_evidence_artifact_id: artifact.artifact_id };
    state.artifacts = [{ ...artifact, artifact_id: "art_unbound", title: "Unbound run artifact" }, artifact];
    const { user } = await openArtifacts(state);
    expect(screen.queryByRole("region", reportRegion)).not.toBeInTheDocument();
    await user.type(screen.getByRole("textbox", { name: "Reviewer reason" }), "Reviewed delivery");
    await user.click(screen.getByRole("button", { name: "Accept artifact" }));
    expect(state.acceptWorkItemArtifact).toHaveBeenCalledWith("work_alpha", {
      company_id: "company_1", artifact_id: artifact.artifact_id, actor_id: "human:operator",
      verdict: "accepted", reason: "Reviewed delivery",
    });
  });

  it("reuses the approved execution key when resubmitting an awaiting-approval item", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.selectedWorkItem!.status = "awaiting_approval";
    state.approvals[0].status = "pending";
    state.workItemError = "execution_approval_required";
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />);
    expect(screen.getByText("approvalRequiredState")).toBeVisible();
    expect(screen.queryByText("execution_approval_required")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "runWork" })).not.toBeInTheDocument();
    state.approvals[0].status = "approved";
    state.approvals[0].metadata = { execution_key: "approved-execution-key" };
    rerender(<ControlPlaneWorkbenchPage />);
    expect(screen.getByText("approvedExecutionBound")).toBeVisible();
    expect(screen.queryByText("execution_approval_required")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "runWork" }));
    expect(state.runWorkItem).toHaveBeenCalledWith("work_alpha", { company_id: "company_1", actor_id: "human:operator" }, "approved-execution-key");
  });

  it("requires a review of the new user after a user-only reassignment", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    Object.assign(state.selectedWorkItem!, { status: "awaiting_approval", owner_user_id: "new-user" });
    const [original] = state.approvals;
    original.status = "approved";
    original.metadata = {
      execution_key: "previous-execution-key",
      execution_work_owner: { owner_agent_id: "dev-agent", owner_user_id: "previous-user" },
    };
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />);

    expect(screen.queryByRole("button", { name: "runWork" })).not.toBeInTheDocument();
    expect(screen.getByText("approvalRequiredState")).toBeVisible();

    state.approvals.push({
      ...original,
      approval_id: "approval_current_owner",
      metadata: {
        execution_key: "current-execution-key",
        execution_work_owner: { owner_agent_id: "dev-agent", owner_user_id: "new-user" },
      },
    });
    rerender(<ControlPlaneWorkbenchPage />);
    expect(screen.getByText("approvedExecutionBound")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "runWork" }));
    expect(state.runWorkItem).toHaveBeenCalledExactlyOnceWith("work_alpha", {
      company_id: "company_1", actor_id: "human:operator",
    }, "current-execution-key");
  });

  it("keeps the native intake key for an identical failed retry until the owner changes", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    Object.assign(state.selectedWorkItem!, {
      status: "failed", owner_agent_id: "requirement-manager", owner_user_id: "previous-user",
    });
    state.unconfirmedWorkRequest = "run";
    const submit = vi.mocked(state.runWorkItem).mockRejectedValue(new Error("intake failed"));
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />);
    const source = "Add an operator export";

    expect(screen.queryByRole("button", { name: "recoverWorkRequest" })).not.toBeInTheDocument();
    await user.type(screen.getByLabelText("sourceText"), source);
    await user.click(screen.getByRole("button", { name: "runIntake" }));
    await screen.findByText("intakeFailed");
    await user.click(screen.getByRole("button", { name: "runIntake" }));
    await screen.findByText("intakeFailed");
    const firstKey = submit.mock.calls[0][1].idempotency_key;
    expect(firstKey).toBeTruthy();
    expect(submit.mock.calls[1][1].idempotency_key).toBe(firstKey);

    state.selectedWorkItem!.owner_user_id = "new-user";
    rerender(<ControlPlaneWorkbenchPage />);
    expect(screen.getByLabelText("sourceText")).toHaveValue("");
    await user.type(screen.getByLabelText("sourceText"), source);
    await user.click(screen.getByRole("button", { name: "runIntake" }));
    await screen.findByText("intakeFailed");
    expect(submit.mock.calls[2][1].idempotency_key).not.toBe(firstKey);
  });

  it.each(["consumed", "superseded"] as const)("replaces a %s native intake fallback key", async (reviewState) => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    Object.assign(state.selectedWorkItem!, { status: "failed", owner_agent_id: "requirement-manager" });
    const submit = vi.mocked(state.runWorkItem).mockRejectedValue(new Error("intake failed"));
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />);

    await user.type(screen.getByLabelText("sourceText"), "Add an operator export");
    await user.click(screen.getByRole("button", { name: "runIntake" }));
    await screen.findByText("intakeFailed");
    const firstKey = submit.mock.calls[0][1].idempotency_key;
    expect(firstKey).toBeTruthy();
    const [original] = state.approvals;
    state.approvals = [{
      ...original,
      source_agent_id: "requirement-manager",
      status: "approved",
      metadata: { execution_key: firstKey },
    }, {
      ...original,
      approval_id: "approval_replacement",
      created_at: "2026-05-01T10:14:00Z",
      status: reviewState === "consumed" ? "approved" : "pending",
      metadata: {
        execution_key: firstKey,
        ...(reviewState === "consumed" && { consumed_execution_id: "execution-used" }),
      },
    }];
    rerender(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "runIntake" }));
    await screen.findByText("intakeFailed");
    expect(submit.mock.calls[1][1].idempotency_key).not.toBe(firstKey);
  });

  it("does not resubmit an approved item with a new key when its approval has no reusable execution key", () => {
    const state = buildWorkbenchState();
    state.selectedWorkItem!.status = "awaiting_approval";
    state.approvals[0].status = "approved";
    state.approvals[0].metadata = {};
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);
    expect(screen.queryByRole("button", { name: "runWork" })).not.toBeInTheDocument();
    expect(screen.getByText("approvedExecutionKeyMissing")).toBeInTheDocument();
    expect(state.runWorkItem).not.toHaveBeenCalled();
  });

  it.each([true, false])("withholds other work while a linked item is unavailable (loading=%s)", (isLoading) => {
    const state = buildWorkbenchState();
    const approvedWork = { approvalId: "approval_alpha", goalId: "goal_alpha", workItemId: "work_missing" };
    useControlPlaneWorkbenchMock.mockReturnValue({
      ...state, approvedWork, isLoading, activeWorkItemId: approvedWork.workItemId, selectedWorkItem: undefined,
    });
    render(<ControlPlaneWorkbenchPage />);
    expect(screen.getByRole("link", { name: "allWork" })).toHaveAttribute("href", "/en/workflows");
    expect(screen.queryByText(state.workItems[0].title)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "runWork" })).not.toBeInTheDocument();
    if (!isLoading) expect(screen.getByText("loadError")).toBeVisible();
  });

  it("runs only the approval chosen in the inbox and only after a click", async () => {
    const user = userEvent.setup();
    const state = workbenchWithConsumedApproval("awaiting_approval");
    const [review] = state.approvals;
    const approvedWork = { approvalId: review.approval_id, goalId: "goal_alpha", workItemId: "work_alpha" };
    review.metadata = { execution_key: "chosen", execution_namespace: "work_item_run" };
    state.approvals.unshift({ ...review, approval_id: "other", metadata: { ...review.metadata, execution_key: "other" } });
    useControlPlaneWorkbenchMock.mockReturnValue({ ...state, approvedWork, approvedWorkCanRun: true });
    render(<ControlPlaneWorkbenchPage />);
    expect(state.runWorkItem).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "runWork" }));
    expect(state.runWorkItem).toHaveBeenCalledExactlyOnceWith("work_alpha", {
      company_id: "company_1", actor_id: "human:operator",
    }, "chosen");
  });

  it.each(["failed", "requirement-manager"] as const)("does not offer an unsupported %s action through a link", (kind) => {
    const state = workbenchWithConsumedApproval("awaiting_approval");
    const approvedWork = { approvalId: "approval_alpha", goalId: "goal_alpha", workItemId: "work_alpha" };
    if (kind === "failed") state.selectedWorkItem!.status = kind;
    else state.selectedWorkItem!.owner_agent_id = kind;
    state.approvals[0].source_agent_id = state.selectedWorkItem!.owner_agent_id!;
    state.approvals[0].metadata = { execution_key: "chosen", execution_namespace: "work_item_run" };
    useControlPlaneWorkbenchMock.mockReturnValue({ ...state, approvedWork, approvedWorkCanRun: true });
    render(<ControlPlaneWorkbenchPage />);
    expect(screen.getByText("linkedApprovalUnavailable")).toBeVisible();
    expect(screen.queryByRole("button", { name: /^(runWork|retryWork)$/ })).not.toBeInTheDocument();
  });

  it.each(["ready", "queued", "awaiting_approval", "failed"] as const)(
    "keeps a spent inbox link from starting another request for %s work", (status) => {
      const state = workbenchWithConsumedApproval("awaiting_approval");
      state.selectedWorkItem!.status = status;
      const approvedWork = { approvalId: "approval_alpha", goalId: "goal_alpha", workItemId: "work_alpha" };
      useControlPlaneWorkbenchMock.mockReturnValue({ ...state, approvedWork });
      render(<ControlPlaneWorkbenchPage />);
      expect(screen.getByText("linkedApprovalUnavailable")).toBeVisible();
      expect(screen.queryByRole("button", { name: /^(runWork|retryWork)$/ })).not.toBeInTheDocument();
      expect(state.runWorkItem).not.toHaveBeenCalled();
      expect(state.retryWorkItem).not.toHaveBeenCalled();
    },
  );

  it.each(["ready", "queued"] as const)("runs %s work without a consumed approval key", async (status) => {
    const user = userEvent.setup();
    const state = workbenchWithConsumedApproval(status);
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "runWork" }));
    expect(state.runWorkItem).toHaveBeenCalledExactlyOnceWith("work_alpha", {
      company_id: "company_1", actor_id: "human:operator",
    }, undefined);
  });

  it.each([
    ["a spent execution", {}],
    ["another company", { company_id: "company_2", metadata: { execution_key: "unused" } }],
    ["another work item", { work_item_id: "work_beta", metadata: { execution_key: "unused" } }],
    ["the previous owner", { source_agent_id: "qa-agent", metadata: { execution_key: "unused" } }],
    ["a manual wake", { metadata: {
      execution_namespace: "manual_wakeup",
      execution_key: "private-manual-wake-key",
      execution_work_owner: { owner_agent_id: "dev-agent", owner_user_id: null },
    } }],
  ] as const)("keeps work awaiting approval when the approval belongs to %s", (_scope, changes) => {
    const state = workbenchWithConsumedApproval("awaiting_approval");
    Object.assign(state.approvals[0], changes);
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);

    expect(screen.queryByRole("button", { name: "runWork" })).not.toBeInTheDocument();
    expect(screen.getByText("approvalRequiredState")).toBeVisible();
    expect(screen.queryByText(/approvedExecutionBound|approvedExecutionKeyMissing/)).not.toBeInTheDocument();
    expect(state.runWorkItem).not.toHaveBeenCalled();
  });

  it.each(["pending", "rejected"] as const)("hides Run when a newer %s review shares the approved key", (status) => {
    const state = buildWorkbenchState();
    state.selectedWorkItem!.status = "awaiting_approval";
    const [original] = state.approvals;
    original.status = "approved";
    original.metadata = { execution_key: "shared-execution-key" };
    state.approvals.unshift({
      ...original,
      approval_id: "approval_replacement",
      status,
      run_id: null,
      created_at: "2026-05-01T10:14:00Z",
      updated_at: "2026-05-01T10:15:00Z",
    });
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);

    expect(screen.queryByRole("button", { name: "runWork" })).not.toBeInTheDocument();
  });

  it.each(["original first", "replacement first"] as const)(
    "requests a fresh key for ready work after consuming the replacement review (%s)", async (order) => {
      const user = userEvent.setup();
      const state = workbenchWithConsumedApproval("ready");
      const [original] = state.approvals;
      const replacement = {
        ...original,
        approval_id: "approval_replacement",
        created_at: "2026-05-01T10:14:00Z",
        updated_at: "2026-05-01T10:15:00Z",
      };
      original.run_id = null;
      original.created_at = "2026-05-01T10:12:00Z";
      original.updated_at = "2026-05-01T10:13:00Z";
      original.metadata = { execution_key: replacement.metadata.execution_key };
      state.approvals = order === "original first" ? [original, replacement] : [replacement, original];
      useControlPlaneWorkbenchMock.mockReturnValue(state);
      render(<ControlPlaneWorkbenchPage />);

      await user.click(screen.getByRole("button", { name: "runWork" }));
      expect(state.runWorkItem).toHaveBeenCalledExactlyOnceWith("work_alpha", {
        company_id: "company_1", actor_id: "human:operator",
      }, undefined);
    },
  );

  it.each(["consumed", "rejected"] as const)("submits the reusable key after an older %s review", async (previousReview) => {
    const user = userEvent.setup();
    const state = workbenchWithConsumedApproval("awaiting_approval");
    const [original] = state.approvals;
    const executionKey = "reusable-execution-key";
    if (previousReview === "rejected") {
      original.status = "rejected";
      original.metadata = { execution_key: executionKey };
    }
    state.approvals.push({
      ...original,
      approval_id: "approval_current",
      status: "approved",
      run_id: null,
      created_at: "2026-05-01T10:14:00Z",
      updated_at: "2026-05-01T10:14:00Z",
      metadata: { execution_key: executionKey },
    });
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);

    expect(screen.getByText("approvedExecutionBound")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "runWork" }));
    expect(state.runWorkItem).toHaveBeenCalledExactlyOnceWith("work_alpha", {
      company_id: "company_1", actor_id: "human:operator",
    }, executionKey);
  });

  it("reassigns to the selected agent without copying the user owner", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    state.selectedWorkItem!.owner_agent_id = null;
    state.selectedWorkItem!.owner_user_id = "operator_1";
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);
    await user.click(screen.getByRole("button", { name: "editWorkItem" }));
    await user.clear(screen.getByLabelText("ownerAgent"));
    await user.type(screen.getByLabelText("ownerAgent"), "qa-agent");
    await user.click(screen.getByRole("button", { name: "save" }));
    expect(vi.mocked(state.reassignWorkItem).mock.calls).toStrictEqual([[
      "work_alpha",
      { company_id: "company_1", owner_agent_id: "qa-agent", actor_id: "human:operator" },
    ]]);
    expect(state.updateWorkItemStatus).not.toHaveBeenCalled();
  });

  it("lets operators manage budget policies from the workbench", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    const [policy] = state.budgetPolicies;
    useControlPlaneWorkbenchMock.mockReturnValue(state);

    const { rerender } = render(<ControlPlaneWorkbenchPage />);

    expect(screen.getByText("budgetPolicies")).toBeInTheDocument();
    expect(screen.getAllByText("dev-agent").length).toBeGreaterThan(0);

    await user.click(screen.getByRole("button", { name: "newBudgetPolicy" }));
    fireEvent.change(screen.getByLabelText("budgetLimit"), { target: { value: "25" } });
    fireEvent.change(screen.getByLabelText("modelAllowlist"), { target: { value: "gpt-5.2, gpt-5.4" } });
    await user.click(screen.getByRole("button", { name: "create" }));

    expect(state.createBudgetPolicy).toHaveBeenCalledWith({
      scope: "agent",
      scope_id: "dev-agent",
      period: "daily",
      status: "active",
      limit_usd: 25,
      warning_threshold: 0.8,
      model_allowlist: ["gpt-5.2", "gpt-5.4"],
    });

    await user.click(screen.getByRole("button", { name: "pause" }));

    expect(state.updateBudgetPolicy).toHaveBeenCalledWith("budget_alpha", {
      status: "paused",
    });
    const pausedPolicy = { ...policy, status: "paused" as const, updated_at: "2026-05-01T10:20:00Z" };
    useControlPlaneWorkbenchMock.mockReturnValue({ ...state, budgetPolicies: [pausedPolicy] });
    rerender(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "edit" }));
    const edit = within(screen.getByRole("dialog", { name: "editBudgetPolicy" }));
    expect(edit.queryByLabelText("scope")).not.toBeInTheDocument();
    expect(edit.queryByLabelText("period")).not.toBeInTheDocument();
    expect(edit.queryByLabelText("scopeId")).not.toBeInTheDocument();
    expect(edit.getByLabelText("status")).toHaveTextContent("statusLabels.paused");
    expect(edit.getByLabelText("budgetLimit")).toHaveValue(12);
    expect(edit.getByLabelText("modelAllowlist")).toHaveValue("gpt-5.2");
    fireEvent.change(edit.getByLabelText("budgetLimit"), { target: { value: "18" } });
    await user.click(edit.getByRole("button", { name: "save" }));

    expect(vi.mocked(state.updateBudgetPolicy).mock.calls).toStrictEqual([
      ["budget_alpha", { status: "paused" }],
      ["budget_alpha", { limit_usd: 18 }],
    ]);
    useControlPlaneWorkbenchMock.mockReturnValue({
      ...state,
      budgetPolicies: [{ ...pausedPolicy, limit_usd: 18, updated_at: "2026-05-01T10:21:00Z" }],
    });
    rerender(<ControlPlaneWorkbenchPage />);
    await user.click(screen.getByRole("button", { name: "edit" }));
    expect(screen.getByLabelText("budgetLimit")).toHaveValue(18);
    expect(screen.getByLabelText("status")).toHaveTextContent("statusLabels.paused");
  });

  it("locks budget edits while an update is pending", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    const [policy] = state.budgetPolicies;
    const request = vi.mocked(state.updateBudgetPolicy);
    const pending = Promise.withResolvers<void>();
    request.mockReturnValueOnce(pending.promise);
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "edit" }));
    const dialog = screen.getByRole("dialog", { name: "editBudgetPolicy" });
    const edit = within(dialog);
    const limit = edit.getByLabelText("budgetLimit");
    fireEvent.change(limit, { target: { value: "18" } });
    const save = edit.getByRole<HTMLButtonElement>("button", { name: "save" });
    act(() => {
      fireEvent.submit(save.form!);
      fireEvent.submit(save.form!);
    });
    useControlPlaneWorkbenchMock.mockReturnValue({ ...state, budgetPolicyActionId: policy.budget_id });
    rerender(<ControlPlaneWorkbenchPage />);

    await user.keyboard("{Escape}");
    expect(dialog).toBeVisible();
    expect(limit).toBeDisabled();
    expect(edit.getByLabelText("warningThreshold")).toBeDisabled();
    expect(edit.getByLabelText("modelAllowlist")).toBeDisabled();
    expect(edit.getByLabelText("status")).toBeDisabled();
    expect(save).toBeDisabled();
    expect(request.mock.calls).toStrictEqual([[policy.budget_id, { limit_usd: 18 }]]);

    useControlPlaneWorkbenchMock.mockReturnValue({
      ...state,
      budgetPolicies: [{ ...policy, limit_usd: 18, updated_at: "2026-05-01T10:20:00Z" }],
    });
    rerender(<ControlPlaneWorkbenchPage />);
    await act(async () => pending.resolve(undefined));

    expect(screen.queryByRole("dialog", { name: "editBudgetPolicy" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "edit" }));
    expect(screen.getByLabelText("budgetLimit")).toHaveValue(18);
    expect(screen.getByLabelText("budgetLimit")).toBeEnabled();

    request.mockRejectedValueOnce(new Error("Update rejected"));
    vi.mocked(toast.error).mockClear();
    const models = screen.getByLabelText("modelAllowlist");
    fireEvent.change(models, { target: { value: "draft-model" } });
    await user.click(screen.getByRole("button", { name: "save" }));
    expect(toast.error).toHaveBeenCalledOnce();
    expect(models).toHaveValue("draft-model");
    expect(models).toBeEnabled();
    expect(request).toHaveBeenCalledTimes(2);
  });

  it.each([0.9, 0.835])("keeps a budget limit draft after a refresh to threshold %s", async (warningThreshold) => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    const [policy] = state.budgetPolicies;
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "edit" }));
    const edit = within(screen.getByRole("dialog", { name: "editBudgetPolicy" }));
    fireEvent.change(edit.getByLabelText("budgetLimit"), { target: { value: "18" } });
    useControlPlaneWorkbenchMock.mockReturnValue({
      ...state,
      budgetPolicies: [{
        ...policy,
        status: "paused",
        limit_usd: 20,
        warning_threshold: warningThreshold,
        model_allowlist: ["gpt-5.4"],
        updated_at: "2026-05-01T10:20:00Z",
      }],
    });
    rerender(<ControlPlaneWorkbenchPage />);

    expect(edit.getByLabelText("budgetLimit")).toHaveValue(18);
    expect(edit.getByLabelText("status")).toHaveTextContent("statusLabels.paused");
    const threshold = edit.getByLabelText("warningThreshold");
    expect(threshold).toHaveValue(warningThreshold);
    expect(edit.getByLabelText("modelAllowlist")).toHaveValue("gpt-5.4");
    const save = edit.getByRole<HTMLButtonElement>("button", { name: "save" });
    expect(threshold).toBeValid();
    expect(save.form).toBeValid();
    await user.click(save);
    expect(vi.mocked(state.updateBudgetPolicy).mock.calls).toStrictEqual([["budget_alpha", { limit_usd: 18 }]]);
  });

  it.each([
    { name: "an untouched limit", limits: [] },
    { name: "an equivalent limit", limits: ["12.00"] },
    { name: "a restored limit", limits: ["18", "12"] },
    { name: "an empty limit", limits: [""] },
  ])("blocks budget saves with $name", async ({ limits }) => {
    const state = buildWorkbenchState();
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    const { rerender } = render(<ControlPlaneWorkbenchPage />);

    fireEvent.click(screen.getByRole("button", { name: "edit" }));
    const edit = within(screen.getByRole("dialog", { name: "editBudgetPolicy" }));
    const limit = edit.getByLabelText("budgetLimit");
    for (const value of limits) {
      fireEvent.change(limit, { target: { value } });
    }
    fireEvent.change(edit.getByLabelText("modelAllowlist"), { target: { value: " gpt-5.2, " } });
    useControlPlaneWorkbenchMock.mockReturnValue({
      ...state,
      budgetPolicies: [{ ...state.budgetPolicies[0], limit_usd: 20, model_allowlist: ["gpt-5.4"] }],
    });
    rerender(<ControlPlaneWorkbenchPage />);

    expect(limit).toHaveValue(limits.at(-1) === "" ? null : 20);
    expect(edit.getByLabelText("modelAllowlist")).toHaveValue("gpt-5.4");
    await act(async () => { fireEvent.submit(limit.closest("form")!); });
    expect(state.updateBudgetPolicy).not.toHaveBeenCalled();
    expect(edit.getByRole("button", { name: "save" })).toBeDisabled();
  });

  it("saves an explicit budget status and an empty model allowlist", async () => {
    const user = userEvent.setup();
    const state = buildWorkbenchState();
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);

    await user.click(screen.getByRole("button", { name: "edit" }));
    const edit = within(screen.getByRole("dialog", { name: "editBudgetPolicy" }));
    fireEvent.keyDown(edit.getByLabelText("status"), { key: "Enter" });
    fireEvent.keyDown(screen.getByRole("option", { name: "statusLabels.paused" }), { key: "Enter" });
    fireEvent.change(edit.getByLabelText("modelAllowlist"), { target: { value: "" } });
    await user.click(edit.getByRole("button", { name: "save" }));

    expect(vi.mocked(state.updateBudgetPolicy).mock.calls).toStrictEqual([[
      "budget_alpha",
      { status: "paused", model_allowlist: [] },
    ]]);
  });

  it("keeps a budget draft after cancellation and restores defaults after creation", async () => {
    const state = buildWorkbenchState();
    useControlPlaneWorkbenchMock.mockReturnValue(state);
    render(<ControlPlaneWorkbenchPage />);

    const open = () => fireEvent.click(screen.getByText("newBudgetPolicy", { selector: "button" }));
    open();
    const limit = screen.getByLabelText("budgetLimit");
    const scope = screen.getByLabelText("scope");
    fireEvent.change(limit, { target: { value: "-1" } });
    expect(screen.getByText("create", { selector: "button" })).toBeDisabled();
    fireEvent.submit(limit.closest("form")!);
    expect(state.createBudgetPolicy).not.toHaveBeenCalled();

    fireEvent.keyDown(scope, { key: "Enter" });
    fireEvent.keyDown(screen.getByRole("option", { name: "scopeLabels.company" }), { key: "Enter" });
    fireEvent.keyDown(document, { key: "Escape" });
    open();
    expect(screen.getByLabelText("budgetLimit")).toHaveValue(-1);
    expect(screen.getByLabelText("scopeId")).toBeDisabled();
    fireEvent.change(screen.getByLabelText("budgetLimit"), { target: { value: "25" } });
    await act(async () => { fireEvent.click(screen.getByText("create", { selector: "button" })); });
    expect(vi.mocked(state.createBudgetPolicy).mock.calls).toStrictEqual([[{
      scope: "company",
      scope_id: undefined,
      period: "daily",
      status: "active",
      limit_usd: 25,
      warning_threshold: 0.8,
      model_allowlist: [],
    }]]);

    open();
    expect(screen.getByLabelText("scope")).toHaveTextContent("scopeLabels.agent");
    expect(screen.getByLabelText("scopeId")).toHaveValue("dev-agent");
    expect(screen.getByLabelText("budgetLimit")).toHaveValue(10);
  });
});
