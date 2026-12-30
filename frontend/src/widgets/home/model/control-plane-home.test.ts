import { describe, expect, it } from "vitest";

import type { ControlPlaneAgentDefinition } from "@/entities/agent";
import type {
  ControlPlaneAgentRun,
  ControlPlaneApproval,
  ControlPlaneWorkItem,
} from "@/entities/control-plane";
import {
  controlPlaneRuntimeForAgent,
  selectHomeOperatorFocus,
  selectPriorityWorkItem,
  summarizeHomeCommandCenter,
} from "./control-plane-home";

const NOW = "2026-05-09T07:00:00.000Z";

function agent(status: string): ControlPlaneAgentDefinition {
  return {
    role_id: "role_test",
    company_id: "cmp_wisdoverse_cell",
    agent_id: "requirement-manager",
    display_name: "Requirement Manager",
    agent_kind: "business_runtime_agent",
    interaction_mode: "direct",
    role: "requirement-manager",
    title: "Requirement Manager",
    domain: "product",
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
    status,
    created_by: "test",
    metadata: {},
    created_at: NOW,
    updated_at: NOW,
  };
}

function run(status: ControlPlaneAgentRun["status"]): ControlPlaneAgentRun {
  return {
    run_id: "run_test",
    company_id: "cmp_wisdoverse_cell",
    agent_id: "requirement-manager",
    status,
    trace_id: null,
    goal_id: null,
    work_item_id: null,
    trigger_event_id: null,
    input_event: null,
    output_events: [],
    started_at: NOW,
    completed_at: status === "running" || status === "pending" ? null : NOW,
    error_category: null,
    error_message: null,
    last_successful_step: null,
    cost_usd: 0,
    input_tokens: 0,
    output_tokens: 0,
    metadata: {},
  };
}

function workItem(status: ControlPlaneWorkItem["status"]): ControlPlaneWorkItem {
  return {
    work_item_id: "work_test",
    company_id: "cmp_wisdoverse_cell",
    title: "Work",
    description: "",
    status,
    priority: "medium",
    goal_id: null,
    owner_agent_id: "requirement-manager",
    owner_user_id: null,
    source: "test",
    external_ref: null,
    dependencies: [],
    approval_required: false,
    metadata: {},
    created_at: NOW,
    updated_at: NOW,
  };
}

function approval(status: ControlPlaneApproval["status"]): ControlPlaneApproval {
  return {
    approval_id: `approval_${status}`,
    company_id: "cmp_wisdoverse_cell",
    category: "technical",
    status,
    requested_by: "test",
    source_agent_id: "requirement-manager",
    proposed_action: "Approve deployment",
    reason: "Needs review",
    risk: "Low",
    rollback_note: "Rollback",
    affected_resources: [],
    artifact_links: [],
    run_id: null,
    work_item_id: null,
    goal_id: null,
    trace_id: null,
    resolved_by: null,
    resolved_at: null,
    expires_at: null,
    metadata: {},
    created_at: NOW,
    updated_at: NOW,
  };
}

describe("controlPlaneRuntimeForAgent", () => {
  it("treats catalog-active agents with no runs as idle, not running", () => {
    // Regression guard: previously this returned `running` because the
    // catalog lifecycle flag `active` was conflated with runtime execution,
    // which painted every seeded agent as live on the home page.
    const runtime = controlPlaneRuntimeForAgent(agent("active"), [], []);

    expect(runtime.status).toBe("idle");
    expect(runtime.health).toBe(50);
    expect(runtime.task_count).toBe(0);
  });

  it("keeps paused lifecycle state visible instead of collapsing it to idle", () => {
    const runtime = controlPlaneRuntimeForAgent(agent("paused"), [], []);

    expect(runtime.status).toBe("paused");
    expect(runtime.health).toBe(0);
  });

  const lifecycles = [
    ["active", "idle"],
    ["paused", "paused"],
    ["stopped", "stopped"],
    ["failed", "error"],
  ] as const;

  it("resolves every role without runs across loaded work states", () => {
    const workStates = [
      [undefined, 0],
      ["queued", 1],
      ["ready", 1],
      ["running", 1],
      ["blocked", 1],
      ["awaiting_approval", 1],
      ["completed", 0],
      ["failed", 0],
      ["cancelled", 0],
    ] as const;
    for (const [lifecycle, fallback] of lifecycles) {
      for (const [workStatus, pending] of workStates) {
        const failed = workStatus === "failed";
        const work = workStatus ? [workItem(workStatus)] : [];
        const runtime = controlPlaneRuntimeForAgent(agent(lifecycle), [], work);

        expect(runtime, `${lifecycle} with ${workStatus ?? "no work"}`).toMatchObject({
          status: failed ? "error" : fallback,
          health: !failed && lifecycle === "active" ? 50 : 0,
          task_count: 0,
          pending_count: pending,
          error_count: failed ? 1 : 0,
        });
      }
    }
  });

  it.each(lifecycles)(
    "uses in-flight evidence across timestamps and encounter order for a %s role",
    (lifecycle, lifecycleStatus) => {
      const inFlightByStatus = {
        pending: true,
        running: true,
        succeeded: false,
        failed: false,
        cancelled: false,
        timed_out: false,
      } satisfies Record<ControlPlaneAgentRun["status"], boolean>;
      const statuses = Object.keys(inFlightByStatus) as ControlPlaneAgentRun["status"][];
      const laterStart = "2026-05-09T08:00:00.000Z";
      const laterCompletion = "2026-05-09T09:00:00.000Z";

      for (const older of statuses) {
        for (const newer of statuses) {
          const earlierRun = { ...run(older), run_id: "run_earlier" };
          const laterRun = {
            ...run(newer),
            run_id: "run_later",
            started_at: laterStart,
            completed_at: inFlightByStatus[newer] ? null : laterCompletion,
          };
          const inFlight = inFlightByStatus[older] || inFlightByStatus[newer];
          const terminalStatus =
            newer === "failed" || newer === "timed_out" ? "error" : lifecycleStatus;
          for (const runs of [[earlierRun, laterRun], [laterRun, earlierRun]]) {
            const runtime = controlPlaneRuntimeForAgent(agent(lifecycle), runs, []);
            expect(runtime.status, `${older} then ${newer}`).toBe(
              inFlight ? "running" : terminalStatus,
            );
            expect(runtime.last_active_at).toBe(laterRun.completed_at ?? laterStart);
          }
        }
      }
    },
  );

  it("surfaces runtime failures from runs and work items as error", () => {
    expect(controlPlaneRuntimeForAgent(agent("active"), [run("failed")], []).status).toBe("error");
    expect(controlPlaneRuntimeForAgent(agent("active"), [], [workItem("failed")]).status).toBe(
      "error",
    );
  });

  it("does not treat a succeeded run as ongoing execution", () => {
    const runtime = controlPlaneRuntimeForAgent(agent("active"), [run("succeeded")], []);

    expect(runtime.status).toBe("idle");
    expect(runtime.task_count).toBe(1);
  });
});

describe("summarizeHomeCommandCenter", () => {
  it("rolls up operator-facing work, approval, run, and cost signals", () => {
    const workItems = [
      workItem("running"),
      { ...workItem("blocked"), work_item_id: "work_blocked" },
      { ...workItem("awaiting_approval"), work_item_id: "work_approval" },
      {
        ...workItem("queued"),
        work_item_id: "work_unassigned",
        owner_agent_id: null,
        goal_id: "goal_test",
      },
    ];
    const runs = [
      { ...run("running"), cost_usd: 1.25, input_tokens: 100, output_tokens: 50 },
      {
        ...run("succeeded"),
        run_id: "run_done",
        started_at: "2026-05-09T08:00:00.000Z",
        completed_at: "2026-05-09T08:30:00.000Z",
        cost_usd: 0.75,
        input_tokens: 25,
        output_tokens: 25,
      },
    ];

    const summary = summarizeHomeCommandCenter({
      agents: [agent("active")],
      runs,
      workItems,
      approvals: [approval("pending"), approval("approved")],
    });

    expect(summary.runningCount).toBe(1);
    expect(summary.openWorkCount).toBe(4);
    expect(summary.attentionCount).toBe(5);
    expect(summary.pendingApprovalCount).toBe(1);
    expect(summary.runningWorkCount).toBe(1);
    expect(summary.blockedWorkCount).toBe(1);
    expect(summary.approvalWorkCount).toBe(1);
    expect(summary.unassignedWorkCount).toBe(1);
    expect(summary.goalLinkedWorkCount).toBe(1);
    expect(summary.completedRunCount).toBe(1);
    expect(summary.latestRun?.run_id).toBe("run_done");
    expect(summary.runCostUsd).toBe(2);
    expect(summary.tokenCount).toBe(200);
  });

  it("selects blocked and failed work before ordinary queued work", () => {
    const queued = {
      ...workItem("queued"),
      work_item_id: "work_queued",
      updated_at: "2026-05-09T08:00:00.000Z",
    };
    const blocked = {
      ...workItem("blocked"),
      work_item_id: "work_blocked",
      updated_at: "2026-05-09T06:00:00.000Z",
    };
    const failed = {
      ...workItem("failed"),
      work_item_id: "work_failed",
      updated_at: "2026-05-09T05:00:00.000Z",
    };

    expect(selectPriorityWorkItem([queued, blocked])?.work_item_id).toBe("work_blocked");
    expect(selectPriorityWorkItem([queued, blocked, failed])?.work_item_id).toBe("work_failed");
  });

  it("selects the operator focus in action priority order", () => {
    const blockedSummary = summarizeHomeCommandCenter({
      agents: [agent("active")],
      runs: [],
      workItems: [workItem("blocked"), workItem("awaiting_approval")],
      approvals: [approval("pending")],
    });
    expect(selectHomeOperatorFocus(blockedSummary)).toMatchObject({
      kind: "resolveBlockers",
      href: "/workflows",
    });

    const waiting = workItem("awaiting_approval");
    const otherWaiting = { ...waiting, work_item_id: "work_other_waiting" };
    const pending = { ...approval("pending"), work_item_id: waiting.work_item_id };
    const secondRequest = { ...pending, approval_id: "approval_second" };
    for (const approvals of [[pending], [pending, secondRequest]]) {
      const approvalSummary = summarizeHomeCommandCenter({
        agents: [agent("active")],
        runs: [],
        workItems: [waiting, otherWaiting],
        approvals,
      });
      expect.soft(selectHomeOperatorFocus(approvalSummary)).toMatchObject({
        kind: "reviewApprovals",
        count: approvals.length,
        href: "/approvals",
      });
    }

    const waitingSummary = summarizeHomeCommandCenter({
      agents: [agent("active")],
      runs: [],
      workItems: [waiting, otherWaiting, { ...workItem("ready"), work_item_id: "work_ready" }],
      approvals: [{ ...approval("approved"), work_item_id: waiting.work_item_id }],
    });
    expect.soft(selectHomeOperatorFocus(waitingSummary)).toMatchObject({
      kind: "checkWaitingWork",
      count: 2,
      href: "/workflows",
    });

    const readySummary = summarizeHomeCommandCenter({
      agents: [agent("active")],
      runs: [],
      workItems: [workItem("ready")],
      approvals: [],
    });
    expect(selectHomeOperatorFocus(readySummary)).toMatchObject({
      kind: "assignWork",
      href: "/workflows",
    });

    const clearSummary = summarizeHomeCommandCenter({
      agents: [agent("active")],
      runs: [],
      workItems: [],
      approvals: [],
    });
    expect(selectHomeOperatorFocus(clearSummary)).toMatchObject({
      kind: "startWork",
      href: "/ingest",
    });
  });
});
