import { act, renderHook, waitFor } from "@testing-library/react";
import { SWRConfig } from "swr";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type {
  acceptControlPlaneWorkItemArtifact,
  ControlPlaneAgentRun,
  ControlPlaneApproval,
  ControlPlaneArtifact,
  ControlPlaneArtifactFilters,
  ControlPlaneBudgetUsageListResponse,
  ControlPlaneGoal,
  ControlPlaneRunFilters,
  ControlPlaneTimelineItem,
  ControlPlaneWorkItem,
  ControlPlaneWorkItemAcceptRequest,
  ControlPlaneWorkItemFilters,
} from "@/entities/control-plane";
import { apiClient, ApiClientError } from "@/lib/api/client";

import { useControlPlaneWorkbench } from "./use-control-plane-workbench";

vi.mock("@/lib/api/client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/api/client")>(),
  apiClient: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
}));

const createdAt = "2026-12-25T10:00:00Z";
const companyId = "company_1";
const goal: Pick<ControlPlaneGoal, "goal_id" | "company_id" | "title" | "status"> = {
  goal_id: "goal_release",
  company_id: companyId,
  title: "Verify release evidence",
  status: "active",
};

const workA: ControlPlaneWorkItem = {
  work_item_id: "work_a",
  company_id: companyId,
  goal_id: goal.goal_id,
  title: "Verify API changes",
  description: "",
  status: "running",
  priority: "medium",
  owner_agent_id: "qa-agent",
  owner_user_id: null,
  source: "manual",
  external_ref: null,
  dependencies: [],
  approval_required: false,
  metadata: {},
  created_at: createdAt,
  updated_at: createdAt,
};
const workB = { ...workA, work_item_id: "work_b", title: "Verify UI changes" };

const createdGoal: ControlPlaneGoal = {
  ...goal,
  goal_id: "goal_followup",
  title: "Confirm follow-up release",
  description: "",
  parent_goal_id: null,
  owner_agent_id: null,
  owner_user_id: null,
  success_metric: "",
  target_value: null,
  current_value: null,
  due_at: null,
  tags: [],
  metadata: {},
  created_at: createdAt,
  updated_at: createdAt,
};
const createdWork = {
  ...workA,
  work_item_id: "work_followup",
  title: "Verify follow-up checks",
  status: "ready",
  owner_agent_id: null,
} satisfies ControlPlaneWorkItem;
const createdOwners = { owner_agent_id: "qa-agent", owner_user_id: "operator_1" };
const createOwnerOptions = { owner_agent_id: " qa-agent ", owner_user_id: " operator_1 " };
const creationCases = [
  {
    create: "createGoal",
    endpoint: "/control-plane/goals",
    reply: createdGoal,
    id: createdGoal.goal_id,
    activeId: "activeGoalId",
    selected: "selectedGoal",
  },
  {
    create: "createWorkItem",
    endpoint: "/control-plane/work-items",
    reply: createdWork,
    id: createdWork.work_item_id,
    activeId: "activeWorkItemId",
    selected: "selectedWorkItem",
  },
] as const;

function makeRun(runId: string, workItem: ControlPlaneWorkItem, startedAt: string): ControlPlaneAgentRun {
  return {
    run_id: runId,
    company_id: companyId,
    goal_id: goal.goal_id,
    work_item_id: workItem.work_item_id,
    agent_id: "qa-agent",
    status: "succeeded",
    trace_id: null,
    trigger_event_id: null,
    input_event: null,
    output_events: [],
    started_at: startedAt,
    completed_at: "2026-12-25T10:20:00Z",
    error_category: null,
    error_message: null,
    last_successful_step: null,
    cost_usd: 0,
    input_tokens: 0,
    output_tokens: 0,
    metadata: {},
  };
}

function makeArtifact(run: ControlPlaneAgentRun): ControlPlaneArtifact {
  return {
    artifact_id: `artifact_${run.run_id}`,
    company_id: companyId,
    goal_id: goal.goal_id,
    work_item_id: run.work_item_id,
    run_id: run.run_id,
    artifact_type: "qa_result",
    title: "QA report",
    uri: `https://example.test/qa/${run.run_id}`,
    content_hash: "a".repeat(64),
    created_by_agent_id: run.agent_id,
    metadata: {},
    created_at: "2026-12-25T10:20:00Z",
  };
}

const runA = makeRun("run_a", workA, "2026-12-25T10:05:00Z");
const runB = makeRun("run_b", workB, "2026-12-25T10:08:00Z");
const latestRunB = makeRun("run_b_latest", workB, "2026-12-25T10:15:00Z");
const artifactA = makeArtifact(runA);
const artifactB = makeArtifact(runB);
const latestArtifactB = makeArtifact(latestRunB);
const review: ControlPlaneWorkItemAcceptRequest = {
  company_id: companyId,
  artifact_id: artifactA.artifact_id,
  actor_id: "human:operator",
  verdict: "accepted",
  reason: "QA checks passed",
};
const executionRequest = {
  company_id: companyId,
  agent_id: runA.agent_id,
  actor_id: "human:operator",
  idempotency_key: "work_a_execution",
};

const listResponses = new Map<string, unknown>([
  ["/control-plane/goals", { goals: [goal], total: 1 }],
  ["/control-plane/decisions", { decisions: [], total: 0 }],
  ["/control-plane/approvals", { approvals: [] }],
  ["/control-plane/budgets/policies", { budget_policies: [], total: 0 }],
  ["/control-plane/budgets/usage", { usage: [] }],
  ["/control-plane/evolution-proposals", { evolution_proposals: [], total: 0 }],
  ["/control-plane/timeline", { timeline: [] }],
]);

type ReviewResult = Awaited<ReturnType<typeof acceptControlPlaneWorkItemArtifact>>;

const reviewReply = {
  work_item: {
    ...workA,
    metadata: { acceptance_id: "acc_a", accepted_artifact_id: artifactA.artifact_id },
  },
  acceptance: {
    acceptance_id: "acc_a",
    artifact_id: review.artifact_id,
    artifact_hash: artifactA.content_hash,
    run_id: runA.run_id,
    verdict: review.verdict,
    actor_id: review.actor_id,
    reason: review.reason,
  },
} satisfies ReviewResult;

function renderWorkbench(showWorkActivity?: boolean, target?: Parameters<typeof useControlPlaneWorkbench>[1]) {
  return renderHook((showActivity) => useControlPlaneWorkbench(showActivity, target), {
    initialProps: showWorkActivity,
    wrapper: ({ children }) => (
      <SWRConfig value={{ provider: () => new Map(), revalidateOnFocus: false, shouldRetryOnError: false }}>
        {children}
      </SWRConfig>
    ),
  });
}

function activityFor(work: ControlPlaneWorkItem, action = "work_item.created") {
  const { company_id, work_item_id } = work;
  const activity: ControlPlaneTimelineItem[] = [
    { type: "audit_event", at: createdAt, data: { company_id, work_item_id, action } },
  ];
  return { work_item: work, activity, total: 1 };
}

const workActivityCost = { run_count: 2, cost_usd: 0.12, estimated_run_count: 1, unmetered_run_count: 0 };

async function startReview() {
  const { result } = renderWorkbench();
  await waitFor(() => expect(result.current.artifacts).toEqual([artifactA]));
  expect(result.current.activeWorkItemId).toBe(workA.work_item_id);

  const request = Promise.withResolvers<ReviewResult>();
  vi.mocked(apiClient.post).mockReturnValueOnce(request.promise);
  let completion!: Promise<void>;
  act(() => {
    completion = result.current.acceptWorkItemArtifact(workA.work_item_id, review);
  });
  expect(apiClient.post).toHaveBeenCalledWith(`/control-plane/work-items/${workA.work_item_id}/accept`, review);

  async function selectWorkB() {
    act(() => result.current.selectWorkItem(workB.work_item_id));
    await waitFor(() => expect(result.current.activeRunId).toBe(latestRunB.run_id));
    act(() => result.current.selectRun(runB.run_id));
    await waitFor(() => expect(result.current.artifacts).toEqual([artifactB]));
  }

  return { result, request, completion, selectWorkB };
}

describe("useControlPlaneWorkbench", () => {
  const readActivity = vi.fn<(path: string) => Promise<ReturnType<typeof activityFor>>>();

  beforeEach(() => {
    readActivity.mockReset();
    vi.mocked(apiClient.post).mockReset();
    vi.mocked(apiClient.patch).mockReset();
    vi.mocked(apiClient.get).mockReset().mockImplementation(async (path, filters) => {
      if (path.endsWith("/activity")) return readActivity(path);
      if (path === "/control-plane/work-items") {
        return { work_items: [workA, workB], total: 2 };
      }
      if (path === "/control-plane/runs") {
        const { work_item_id } = (filters ?? {}) as ControlPlaneRunFilters;
        const runs = [latestRunB, runB, runA].filter((run) => run.work_item_id === work_item_id);
        return { runs };
      }
      if (path === "/control-plane/artifacts") {
        const { run_id, work_item_id } = (filters ?? {}) as ControlPlaneArtifactFilters;
        const artifacts = [artifactA, artifactB, latestArtifactB].filter(
          (artifact) => artifact.run_id === run_id && artifact.work_item_id === work_item_id,
        );
        return { artifacts, total: artifacts.length };
      }
      if (!listResponses.has(path)) throw new Error(`Unexpected GET ${path}`);
      return listResponses.get(path);
    });
  });

  it("loads the requested work and its goal beyond both lists without dispatching", async () => {
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    const target = { goalId: createdGoal.goal_id, workItemId: createdWork.work_item_id, approvalId: "chosen" };
    const work = { ...createdWork, goal_id: target.goalId };
    get.mockImplementation(async (path, filters) => {
      if (path === `/control-plane/goals/${target.goalId}`) return createdGoal;
      if (path === `/control-plane/work-items/${target.workItemId}`) return work;
      return defaultGet(path, filters);
    });
    const { result } = renderWorkbench(false, target);
    expect(result.current.activeWorkItemId).toBe(target.workItemId);
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(work));
    expect(result.current.selectedGoal).toEqual(createdGoal);
    expect(result.current.workItems).toContainEqual(work);
    expect(result.current.goals).toContainEqual(createdGoal);
    expect(result.current.approvedWork).toEqual(target);
    expect(apiClient.post).not.toHaveBeenCalled();
    act(() => result.current.selectGoal(goal.goal_id));
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(workA));
    expect(result.current.approvedWork).toBeUndefined();
  });

  it.each([
    { work_item_id: "elsewhere" }, { company_id: "another" }, { goal_id: "another" }, null,
  ])("never substitutes another item for an unavailable link (%j)", async (change) => {
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    const target = { goalId: goal.goal_id, workItemId: createdWork.work_item_id, approvalId: "chosen" };
    get.mockImplementation(async (path, filters) => {
      if (path !== `/control-plane/work-items/${target.workItemId}`) return defaultGet(path, filters);
      if (!change) throw new ApiClientError(404, "work_item_not_found");
      return { ...createdWork, ...change };
    });
    const { result } = renderWorkbench(false, target);
    await waitFor(() => expect(result.current.error).toBeTruthy());
    expect(result.current.activeWorkItemId).toBe(target.workItemId);
    expect(result.current.selectedWorkItem).toBeUndefined();
    expect(apiClient.post).not.toHaveBeenCalled();
  });

  it("binds dispatch to the named approval only after the history is complete", async () => {
    const target = { goalId: goal.goal_id, workItemId: workA.work_item_id, approvalId: "chosen" };
    const review = {
      approval_id: target.approvalId, company_id: companyId, goal_id: target.goalId, work_item_id: target.workItemId,
      source_agent_id: workA.owner_agent_id, created_at: createdAt, status: "approved",
      metadata: { execution_namespace: "work_item_run", execution_key: "chosen-key" },
    };
    const others = Array.from({ length: 199 }, (_, i) => ({
      ...review, approval_id: `other-${i}`, metadata: { ...review.metadata, execution_key: `key-${i}` },
    }));
    let consumed = false;
    let page: { next_cursor?: string | null } = {};
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    const item = { ...workA, status: "awaiting_approval", approval_required: true };
    get.mockImplementation(async (path, filters) => {
      if (path === "/control-plane/work-items") return { work_items: [item] };
      if (path === "/control-plane/approvals") {
        const latest = consumed ? { ...review, metadata: { ...review.metadata, consumed_execution_id: "settled" } } : review;
        return { approvals: [...others, latest], ...page };
      }
      return defaultGet(path, filters);
    });
    const { result } = renderWorkbench(false, target);
    const payload = { company_id: companyId, actor_id: "human:operator" };
    const start = (key?: string) => result.current.runWorkItem(target.workItemId, payload, key);
    await waitFor(() => expect(result.current.approvals).toHaveLength(200));
    expect(get).toHaveBeenCalledWith("/control-plane/approvals", {
      company_id: companyId, work_item_id: target.workItemId, limit: 200,
    });
    expect(result.current.approvedWorkCanRun).toBe(false);
    await expect(start()).rejects.toThrow();
    page = { next_cursor: "older" };
    await act(async () => { result.current.refresh(); });
    expect(result.current.approvedWorkCanRun).toBe(false);
    await expect(start("chosen-key")).rejects.toThrow();
    page = { next_cursor: null };
    await act(async () => { result.current.refresh(); });
    await waitFor(() => expect(result.current.approvedWorkCanRun).toBe(true));
    act(() => result.current.selectGoal(target.goalId));
    expect(result.current.activeWorkItemId).toBe(target.workItemId);
    expect(result.current.approvedWork).toEqual(target);
    await expect(start("key-0")).rejects.toThrow();
    await expect(result.current.retryWorkItem(target.workItemId, payload)).rejects.toThrow();
    expect(apiClient.post).not.toHaveBeenCalled();
    const post = vi.mocked(apiClient.post)
      .mockImplementationOnce(async () => {
        consumed = true;
        throw new TypeError("Lost reply");
      })
      .mockResolvedValueOnce({ work_item: workA, run: runA });
    await act(async () => { await expect(start()).rejects.toThrow("Lost reply"); });
    expect(result.current.unconfirmedWorkRequest).toBe("run");
    await act(async () => { await start(); });
    expect(post).toHaveBeenCalledTimes(2);
    expect(post.mock.calls[0]).toEqual(post.mock.calls[1]);
    expect(post).toHaveBeenCalledWith(`/control-plane/work-items/${target.workItemId}/run`, {
      ...payload, idempotency_key: "chosen-key",
    });
    expect(result.current.unconfirmedWorkRequest).toBeUndefined();
    expect(result.current.approvedWorkCanRun).toBe(false);
    await expect(start()).rejects.toThrow();
    expect(post).toHaveBeenCalledTimes(2);
  });

  it.each(creationCases)("$create keeps the saved selection when its list refresh fails", async ({
    create, endpoint, reply, id, activeId, selected,
  }) => {
    const refreshError = new ApiClientError(503, "list_unavailable");
    const listedRecord = { ...reply, title: "Follow-up verified by the list" };
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    const post = vi.mocked(apiClient.post);
    let persisted = false;
    let recovered = false;
    get.mockImplementation(async (path, filters) => {
      if (!persisted || path !== endpoint) return defaultGet(path, filters);
      if (!recovered) throw refreshError;
      return path === "/control-plane/goals"
        ? { goals: [goal, listedRecord], total: 2 }
        : { work_items: [workA, workB, listedRecord], total: 3 };
    });
    post.mockImplementationOnce(async () => {
      persisted = true;
      return reply;
    });

    const { result } = renderWorkbench();
    await waitFor(() => expect(result.current).toMatchObject({ selectedGoal: goal, selectedWorkItem: workA }));

    await act(async () => {
      await result.current[create]({ title: reply.title });
    });

    await waitFor(() => expect(result.current.error).toBe(refreshError));
    expect(result.current[activeId]).toBe(id);
    expect(result.current[selected]).toBeUndefined();
    if (create === "createGoal") expect(result.current.goals).toEqual([goal]);
    else expect(result.current.workItems).toEqual([workA, workB]);

    recovered = true;
    act(() => result.current.refresh());
    await waitFor(() => {
      expect(result.current.error).toBeUndefined();
      expect(result.current[selected]).toEqual(listedRecord);
    });
    expect(result.current[activeId]).toBe(id);
    expect(post).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledWith(endpoint, expect.objectContaining({ title: reply.title }));
  });

  it.each(creationCases)("$create accepts spaces in the company ID and title and trims description and owners", async ({ create, reply, id, activeId }) => {
    const company = "研发 一组";
    const title = "确认 交付结果";
    const description = "Check API and UI evidence";
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    get.mockImplementation(async (path, filters) => {
      if (path === "/control-plane/goals") return { goals: [{ ...goal, company_id: company }], total: 1 };
      if (path === "/control-plane/work-items") return { work_items: [], total: 0 };
      return defaultGet(path, filters);
    });
    vi.mocked(apiClient.post).mockResolvedValueOnce({ ...reply, ...createdOwners, company_id: company, title, description });
    const { result } = renderWorkbench();
    await waitFor(() => expect(result.current.selectedGoal?.company_id).toBe(company));
    await act(async () => result.current[create]({ title, description: ` ${description} `, ...createOwnerOptions }));
    expect(result.current[activeId]).toBe(id);
  });

  it.each([
    ["goal without an ID", "createGoal", { title: createdGoal.title, company_id: companyId }],
    ["goal with a blank ID", "createGoal", { ...createdGoal, goal_id: "  " }],
    ["work without an ID", "createWorkItem", { title: createdWork.title, company_id: companyId, goal_id: goal.goal_id }],
    ["work with a blank ID", "createWorkItem", { ...createdWork, work_item_id: "  " }],
    ["work from a different goal", "createWorkItem", { ...createdWork, goal_id: createdGoal.goal_id }],
    ["goal from a different company", "createGoal", { ...createdGoal, company_id: "company_other" }],
    ["work from a different company", "createWorkItem", { ...createdWork, company_id: "company_other" }],
    ["goal from a different default company", "createGoal", { ...createdGoal, company_id: "company_other" }, {}],
    ["work outside the selected goal's company", "createWorkItem", { ...createdWork, company_id: "company_other" }, {}],
    ["goal without a company", "createGoal", { ...createdGoal, company_id: undefined }, {}],
    ["goal with a blank company", "createGoal", { ...createdGoal, company_id: "  " }, {}],
    ["goal with a numeric ID", "createGoal", { ...createdGoal, goal_id: 42 }],
    ["work with a spaced ID", "createWorkItem", { ...createdWork, work_item_id: "work followup" }],
    ["goal with a different title", "createGoal", createdGoal, { title: "A different release" }],
    ["work receipt for a goal", "createGoal", createdWork],
    ["work missing required approval", "createWorkItem", createdWork, { approval_required: true }],
    ...creationCases.flatMap(({ create, reply }) => [
      [`${create} receipt with a different description`, create, { ...reply, description: "Different evidence" }, { description: " Check API and UI evidence " }],
      [`${create} receipt without an agent owner`, create, { ...reply, ...createdOwners, owner_agent_id: null }, createOwnerOptions],
      [`${create} receipt with the wrong agent owner`, create, { ...reply, ...createdOwners, owner_agent_id: "other-agent" }, createOwnerOptions],
      [`${create} receipt without a user owner`, create, { ...reply, ...createdOwners, owner_user_id: null }, createOwnerOptions],
      [`${create} receipt with the wrong user owner`, create, { ...reply, ...createdOwners, owner_user_id: "operator_2" }, createOwnerOptions],
    ] as const),
  ] as const)("rejects an unconfirmed %s creation without selecting the response", async (
    _case, create, reply, options = { company_id: companyId },
  ) => {
    const post = vi.mocked(apiClient.post);
    post.mockResolvedValueOnce(reply);
    const { result } = renderWorkbench();
    await waitFor(() => expect(result.current).toMatchObject({ selectedGoal: goal, selectedWorkItem: workA }));

    await act(async () => {
      await expect(result.current[create]({ title: reply.title, ...options })).rejects.toThrow(/unconfirmed/i);
    });

    expect(result.current.selectedGoal).toEqual(goal);
    expect(result.current.selectedWorkItem).toEqual(workA);
    expect(post).toHaveBeenCalledTimes(1);
  });

  it.each(creationCases)("$create keeps the goal and work selected while its reply was pending", async ({ create, reply }) => {
    const otherGoal = { ...goal, goal_id: "goal_other", title: "Review operations" };
    const otherWork = { ...workA, work_item_id: "work_other", goal_id: otherGoal.goal_id };
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    get.mockImplementation(async (path, filters) => {
      if (path === "/control-plane/goals") return { goals: [goal, otherGoal], total: 2 };
      if (path === "/control-plane/work-items" && (filters as ControlPlaneWorkItemFilters)?.goal_id === otherGoal.goal_id) {
        return { work_items: [otherWork], total: 1 };
      }
      return defaultGet(path, filters);
    });
    const request = Promise.withResolvers<typeof reply>();
    vi.mocked(apiClient.post).mockReturnValueOnce(request.promise);
    const { result } = renderWorkbench();
    await waitFor(() => expect(result.current).toMatchObject({ selectedGoal: goal, selectedWorkItem: workA }));
    let completion!: Promise<unknown>;
    act(() => {
      completion = result.current[create]({ title: reply.title });
    });

    act(() => result.current.selectGoal(otherGoal.goal_id));
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(otherWork));
    await act(async () => {
      request.resolve(reply);
      await completion;
    });

    expect(result.current.selectedGoal).toEqual(otherGoal);
    expect(result.current.selectedWorkItem).toEqual(otherWork);
  });

  it("keeps explicitly selected work when an earlier work creation finishes", async () => {
    const request = Promise.withResolvers<ControlPlaneWorkItem>();
    vi.mocked(apiClient.post).mockReturnValueOnce(request.promise);
    const { result } = renderWorkbench();
    await waitFor(() => expect(result.current).toMatchObject({ selectedGoal: goal, selectedWorkItem: workA }));
    let completion!: Promise<unknown>;
    act(() => {
      completion = result.current.createWorkItem({ title: createdWork.title });
    });

    act(() => result.current.selectWorkItem(workB.work_item_id));
    await act(async () => {
      request.resolve(createdWork);
      await completion;
    });

    expect(result.current.selectedWorkItem).toEqual(workB);
  });

  it.each(["before submission", "during a pending POST"])("keeps the work creation goal when the goal list reorders %s", async (phase) => {
    const otherGoal = { ...goal, goal_id: "goal_other", title: "Review operations" };
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    let reordered = false;
    get.mockImplementation(async (path, filters) => path === "/control-plane/goals"
      ? { goals: reordered ? [otherGoal, goal] : [goal, otherGoal], total: 2 }
      : defaultGet(path, filters));
    const request = Promise.withResolvers<never>();
    vi.mocked(apiClient.post).mockReturnValueOnce(request.promise);
    const { result } = renderWorkbench();
    await waitFor(() => expect(result.current).toMatchObject({ selectedGoal: goal, selectedWorkItem: workA }));
    act(() => result.current.selectWorkItem(workB.work_item_id));
    await waitFor(() => expect(result.current.activeRunId).toBe(latestRunB.run_id));
    act(() => result.current.selectRun(runB.run_id));
    let completion!: Promise<unknown>;
    act(() => {
      if (phase === "before submission") {
        result.current.pinActiveGoal();
        return;
      }
      completion = result.current.createWorkItem({ title: createdWork.title }).catch((error: unknown) => error);
    });

    reordered = true;
    act(() => result.current.refresh());
    await waitFor(() => expect(result.current.goals[0]).toEqual(otherGoal));
    expect(result.current.activeGoalId).toBe(goal.goal_id);
    expect(result.current.selectedWorkItem).toEqual(workB);
    expect(result.current.activeRunId).toBe(runB.run_id);
    if (phase === "before submission") {
      expect(apiClient.post).not.toHaveBeenCalled();
      return;
    }
    const failure = new ApiClientError(422, "invalid_work_item");
    await act(async () => {
      request.reject(failure);
      expect(await completion).toBe(failure);
    });
    expect(result.current.selectedGoal).toEqual(goal);
  });

  it("loads read-only work activity on demand", async () => {
    const workItem = { ...workA, work_item_id: "work_a#review" };
    const path = "/control-plane/work-items/work_a%23review/activity";
    const response = { ...activityFor(workItem), cost_summary: workActivityCost };
    const pending = Promise.withResolvers<typeof response>();
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    get.mockImplementation(async (requestPath, filters) =>
      requestPath === "/control-plane/work-items"
        ? { work_items: [workItem], total: 1 }
        : defaultGet(requestPath, filters),
    );
    readActivity.mockReturnValue(pending.promise);

    const { result, rerender } = renderWorkbench();
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(workItem));
    expect(readActivity).not.toHaveBeenCalled();
    expect(result.current.workActivity).toEqual([]);
    expect(result.current.workActivityCost).toBeUndefined();
    expect(result.current.isWorkActivityLoading).toBe(false);
    expect(result.current.workActivityError).toBeFalsy();

    rerender(true);
    await waitFor(() => expect(get).toHaveBeenCalledWith(path, { company_id: workItem.company_id, limit: 100 }));
    expect(result.current.workActivity).toEqual([]);
    expect(result.current.workActivityCost).toBeUndefined();
    expect(result.current.isWorkActivityLoading).toBe(true);

    await act(async () => pending.resolve(response));
    expect(result.current.workActivity).toEqual(response.activity);
    expect(result.current.workActivityCost).toEqual(response.cost_summary);
    expect(result.current.isWorkActivityLoading).toBe(false);
    expect(result.current.workActivityError).toBeFalsy();

    rerender(false);
    expect(result.current.workActivity).toEqual([]);
    expect(result.current.workActivityCost).toBeUndefined();
    expect(readActivity).toHaveBeenCalledTimes(1);
    expect(apiClient.post).not.toHaveBeenCalled();
  });

  it("keeps activity on the selected work across delayed reads and run changes", async () => {
    const first = { ...activityFor(workA), cost_summary: workActivityCost };
    const second = { ...activityFor(workB), cost_summary: { ...workActivityCost, cost_usd: 0.37 } };
    const pending = Promise.withResolvers<typeof first>();
    readActivity.mockReturnValueOnce(pending.promise).mockResolvedValue(second);
    const { result } = renderWorkbench(true);
    await waitFor(() => expect(readActivity).toHaveBeenCalledWith("/control-plane/work-items/work_a/activity"));

    act(() => result.current.selectWorkItem(workB.work_item_id));
    await waitFor(() => expect(result.current.workActivity).toEqual(second.activity));
    expect(result.current.workActivityCost).toEqual(second.cost_summary);
    await act(async () => pending.resolve(first));
    expect(result.current.workActivity).toEqual(second.activity);
    expect(result.current.workActivityCost).toEqual(second.cost_summary);
    await waitFor(() => expect(result.current.activeRunId).toBe(latestRunB.run_id));
    act(() => result.current.selectRun(runB.run_id));
    await waitFor(() => expect(result.current.activeRunId).toBe(runB.run_id));
    expect(result.current.workActivity).toEqual(second.activity);
    expect(result.current.workActivityCost).toEqual(second.cost_summary);

    act(() => result.current.selectWorkItem("work_missing"));
    expect(result.current.workActivity).toEqual([]);
    expect(result.current.workActivityCost).toBeUndefined();
    expect(readActivity).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["a failed request", null],
    ["a different work item", activityFor(workB)],
    ["a different company", activityFor({ ...workA, company_id: "company_2" })],
    ["a foreign row", { ...activityFor(workB), work_item: workA }],
    ["more than 100 entries", { ...activityFor(workA), activity: Array(101).fill(activityFor(workA).activity[0]) }],
  ] as const)("hides stale work activity after %s", async (_, replacement) => {
    const response = { ...activityFor(workA), cost_summary: workActivityCost };
    readActivity.mockResolvedValueOnce(response);
    if (replacement) readActivity.mockResolvedValue(replacement);
    else readActivity.mockRejectedValue(new Error("Work activity read failed"));

    const { result } = renderWorkbench(true);
    await waitFor(() => expect(result.current.workActivity).toEqual(response.activity));
    expect(result.current.workActivityCost).toEqual(response.cost_summary);
    act(() => result.current.refresh());
    await waitFor(() => expect(result.current.workActivityError).toBeTruthy());
    expect(result.current.workActivity).toEqual([]);
    expect(result.current.workActivityCost).toBeUndefined();
    expect(result.current.isWorkActivityLoading).toBe(false);
  });

  it.each([true, false])("refreshes activity after acceptance with the tab open: %s", async (visible) => {
    const response = activityFor(workA);
    const updated = activityFor(workA, "outcome.accepted");
    readActivity.mockResolvedValueOnce(response).mockResolvedValue(updated);
    vi.mocked(apiClient.post).mockResolvedValue({ work_item: workA, acceptance: { artifact_id: review.artifact_id } });

    const { result, rerender } = renderWorkbench(true);
    await waitFor(() => expect(result.current.workActivity).toEqual(response.activity));
    if (!visible) rerender(false);
    await act(async () => result.current.acceptWorkItemArtifact(workA.work_item_id, review));
    if (!visible) {
      expect(readActivity).toHaveBeenCalledTimes(1);
      rerender(true);
    }
    await waitFor(() => expect(result.current.workActivity).toEqual(updated.activity));
  });

  it.each([
    { action: "runWorkItem", endpoint: "run", initialStatus: "ready" },
    { action: "retryWorkItem", endpoint: "retry", initialStatus: "failed" },
  ] as const)("shows the pending approval after $action is denied", async ({ action, endpoint, initialStatus }) => {
    const workItem = { ...workA, status: initialStatus, approval_required: true } satisfies ControlPlaneWorkItem;
    const pendingApproval = {
      approval_id: "approval_work_a_execution",
      company_id: companyId,
      work_item_id: workItem.work_item_id,
      source_agent_id: executionRequest.agent_id,
      status: "pending",
      metadata: { execution_key: executionRequest.idempotency_key },
    } satisfies Pick<ControlPlaneApproval, "approval_id" | "company_id" | "work_item_id" | "source_agent_id" | "status" | "metadata">;
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    let approvalPersisted = false;
    const refresh = Promise.withResolvers<void>();
    get.mockImplementation(async (path, filters) => {
      if (approvalPersisted) await refresh.promise;
      if (path === "/control-plane/work-items") {
        const currentWork: ControlPlaneWorkItem = approvalPersisted
          ? { ...workItem, status: "awaiting_approval" }
          : workItem;
        return { work_items: [currentWork, workB], total: 2 };
      }
      if (path === "/control-plane/approvals" && approvalPersisted) {
        return { approvals: [pendingApproval] };
      }
      return defaultGet(path, filters);
    });
    const error = new ApiClientError(403, "execution_approval_required");
    const post = vi.mocked(apiClient.post);
    post.mockImplementation(async () => {
      approvalPersisted = true;
      throw error;
    });

    const { result } = renderWorkbench();
    await waitFor(() => {
      expect(result.current.selectedWorkItem).toEqual(workItem);
      expect(result.current.isEvidenceLoading).toBe(false);
    });
    expect(result.current.approvals).toEqual([]);
    get.mockClear();

    let denial!: Promise<unknown>;
    act(() => {
      denial = result.current[action](workItem.work_item_id, executionRequest).catch((cause) => cause);
    });
    await waitFor(() => expect(get).toHaveBeenCalledWith(
      "/control-plane/approvals", expect.objectContaining({ company_id: companyId, work_item_id: workItem.work_item_id }),
    ));
    expect(result.current.workItemAction).toBe(workItem.work_item_id);
    await act(async () => {
      refresh.resolve();
      expect(await denial).toBe(error);
    });

    await waitFor(() => {
      expect(result.current.selectedWorkItem).toMatchObject({
        work_item_id: workItem.work_item_id,
        status: "awaiting_approval",
      });
      expect(result.current.approvals).toEqual([pendingApproval]);
    });
    expect(get).toHaveBeenCalledWith("/control-plane/work-items", expect.objectContaining({ goal_id: goal.goal_id }));
    expect(result.current.workItemError).toBe(error.detail);
    expect(post).toHaveBeenCalledExactlyOnceWith(
      `/control-plane/work-items/${workItem.work_item_id}/${endpoint}`,
      executionRequest,
    );
  });

  it.each([
    { action: "runWorkItem", endpoint: "run", initialStatus: "ready", failure: "a network error", error: new TypeError("Failed to fetch") },
    { action: "runWorkItem", endpoint: "run", initialStatus: "ready", failure: "a gateway error", error: new ApiClientError(502, "Bad Gateway") },
    { action: "retryWorkItem", endpoint: "retry", initialStatus: "failed", failure: "a timeout", error: new ApiClientError(408, "Request timeout") },
    { action: "retryWorkItem", endpoint: "retry", initialStatus: "failed", failure: "an invalid success body", error: new ApiClientError(200, "Invalid JSON response") },
  ] as const)("reuses the $endpoint request after $failure until it receives a receipt", async ({
    action, endpoint, initialStatus, error,
  }) => {
    const workItem = { ...workA, status: initialStatus } satisfies ControlPlaneWorkItem;
    const receipt = { work_item: { ...workA, status: "blocked" }, run: runA } as const;
    let listedWork: ControlPlaneWorkItem = workItem;
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    get.mockImplementation((path, filters) => path === "/control-plane/work-items"
      ? Promise.resolve({ work_items: [listedWork, workB], total: 2 })
      : defaultGet(path, filters));
    const nextReceipt = { work_item: workA, run: { ...runA, run_id: "run_a_next" } };
    const post = vi.mocked(apiClient.post)
      .mockImplementationOnce(async () => {
        listedWork = receipt.work_item;
        throw error;
      })
      .mockResolvedValueOnce(receipt)
      .mockResolvedValueOnce(nextReceipt);
    const { result } = renderWorkbench();
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(workItem));

    const path = `/control-plane/work-items/${workItem.work_item_id}/${endpoint}`;
    const payload = { company_id: workItem.company_id, actor_id: "human:operator" };
    const submit = () => result.current[action](workItem.work_item_id, { ...payload });
    await act(async () => {
      await expect(submit()).rejects.toBe(error);
    });
    const requestWithKey = { ...payload, idempotency_key: expect.any(String) };
    expect(result.current.selectedWorkItem?.status).toBe("blocked");
    expect(result.current.unconfirmedWorkRequest).toBe(endpoint);
    expect(post).toHaveBeenCalledExactlyOnceWith(path, requestWithKey);
    const [, originalBody] = post.mock.calls[0];

    await act(async () => {
      await expect(submit()).resolves.toEqual(receipt);
    });
    expect(post).toHaveBeenCalledTimes(2);
    expect(post).toHaveBeenNthCalledWith(2, path, originalBody);
    expect(result.current.unconfirmedWorkRequest).toBeUndefined();

    await act(async () => {
      await expect(submit()).resolves.toEqual(nextReceipt);
    });
    expect(post).toHaveBeenCalledTimes(3);
    expect(post).toHaveBeenNthCalledWith(3, path, requestWithKey);
    expect(post).not.toHaveBeenNthCalledWith(3, path, originalBody);
  });

  it.each(([
    { action: "runWorkItem", endpoint: "run", initialStatus: "ready" },
    { action: "retryWorkItem", endpoint: "retry", initialStatus: "failed" },
  ] as const).flatMap((command) => [
    new ApiClientError(409, "agent_not_runnable"),
    new ApiClientError(409, "executor_contract_invalid"),
    new ApiClientError(401, "unauthorized"),
    new ApiClientError(429, "Too Many Requests"),
    new ApiClientError(404, "work_item_not_found"),
  ].map((denial) => ({ ...command, denial }))))(
    "keeps the original $endpoint request after $denial.status $denial.detail",
    async ({ action, endpoint, initialStatus, denial }) => {
      const workItem = { ...workA, status: initialStatus };
      const receipt = { work_item: { ...workA, status: "blocked" }, run: runA };
      const lostReply = new TypeError("Failed to fetch");
      const staleRead = new ApiClientError(503, "Work list unavailable");
      const get = vi.mocked(apiClient.get);
      const defaultGet = get.getMockImplementation()!;
      let workList: ControlPlaneWorkItem[] | undefined = [workItem, workB];
      get.mockImplementation(async (path, filters) => {
        if (path !== "/control-plane/work-items") return defaultGet(path, filters);
        if (workList === undefined) throw staleRead;
        return { work_items: workList, total: workList.length };
      });
      const post = vi.mocked(apiClient.post)
        .mockRejectedValueOnce(lostReply)
        .mockRejectedValueOnce(denial)
        .mockResolvedValueOnce(receipt);
      const { result } = renderWorkbench();
      await waitFor(() => expect(result.current.selectedWorkItem).toEqual(workItem));
      const path = `/control-plane/work-items/${workItem.work_item_id}/${endpoint}`;
      const payload = { company_id: companyId, actor_id: "human:operator" };
      const submit = () => result.current[action](workItem.work_item_id, payload);
      workList = undefined;

      await act(async () => { await expect(submit()).rejects.toBe(lostReply); });
      expect(result.current.unconfirmedWorkRequest).toBe(endpoint);
      expect(result.current.selectedWorkItem).toEqual(workItem);
      expect(post).toHaveBeenCalledTimes(1);
      const [, originalBody] = post.mock.calls[0];

      get.mockClear();
      await act(async () => { await expect(submit()).rejects.toBe(denial); });
      expect(post).toHaveBeenCalledTimes(2);
      expect(post).toHaveBeenNthCalledWith(2, path, originalBody);
      expect(result.current.unconfirmedWorkRequest).toBe(endpoint);
      expect(get).toHaveBeenCalledWith("/control-plane/work-items", expect.any(Object));

      workList = [receipt.work_item, workB];
      await act(async () => { await expect(submit()).resolves.toEqual(receipt); });
      expect(post).toHaveBeenCalledTimes(3);
      expect(post).toHaveBeenNthCalledWith(3, path, originalBody);
      expect(result.current.unconfirmedWorkRequest).toBeUndefined();
    },
  );

  it.each(["status", "reassign"] as const)("uses the %s receipt to discard an old owner's request", async (action) => {
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    let workListUnavailable = false;
    get.mockImplementation(async (path, filters) => {
      if (path === "/control-plane/work-items" && workListUnavailable) {
        throw new ApiClientError(503, "Work list unavailable");
      }
      return defaultGet(path, filters);
    });
    const { result } = renderWorkbench();
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(workA));
    const payload = { company_id: companyId, actor_id: "human:operator" };
    const lostReply = new TypeError("Failed to fetch");
    const post = vi.mocked(apiClient.post).mockRejectedValueOnce(lostReply);
    await act(async () => {
      await expect(result.current.runWorkItem(workA.work_item_id, payload)).rejects.toBe(lostReply);
    });
    expect(result.current.unconfirmedWorkRequest).toBe("run");

    workListUnavailable = true;
    const owner = { owner_agent_id: "new-owner" };
    const receipt = { ...workA, ...owner };
    await act(async () => {
      if (action === "status") {
        vi.mocked(apiClient.patch).mockResolvedValueOnce({ ...receipt, status: "ready" });
        await result.current.updateWorkItemStatus(workA.work_item_id, { ...payload, ...owner, status: "ready" });
      } else {
        post.mockResolvedValueOnce(receipt);
        await result.current.reassignWorkItem(workA.work_item_id, { ...payload, ...owner });
      }
    });
    expect(result.current.selectedWorkItem).toEqual(workA);
    expect(result.current.unconfirmedWorkRequest).toBeUndefined();
  });

  it.each([
    new ApiClientError(502, "local_adapter_failed"),
    new ApiClientError(502, "process_executor_failed"),
    new ApiClientError(502, "http_executor_failed"),
    new ApiClientError(502, "executor_cost_ceiling_exceeded"),
    new ApiClientError(502, "executor_contract_invalid"),
    new ApiClientError(502, "executor_output_limit_exceeded"),
    new ApiClientError(502, "agent_wakeup_failed"),
    new ApiClientError(504, "local_adapter_timeout"),
    new ApiClientError(409, "previous_attempt_failed"),
    new ApiClientError(409, "execution_terminated"),
    new ApiClientError(409, "work_item_owner_changed"),
    new ApiClientError(403, "execution_approval_required"),
  ])("clears unconfirmed execution after $detail", async (error) => {
    const { result } = renderWorkbench();
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(workA));
    const payload = { company_id: companyId, actor_id: "human:operator" };
    const submit = () => result.current.runWorkItem(workA.work_item_id, payload);
    const path = `/control-plane/work-items/${workA.work_item_id}/run`;
    const post = vi.mocked(apiClient.post);
    const lostReply = new TypeError("Failed to fetch");
    if (error.detail !== "local_adapter_failed") {
      post.mockRejectedValueOnce(lostReply);
      await act(async () => { await expect(submit()).rejects.toBe(lostReply); });
      expect(result.current.unconfirmedWorkRequest).toBe("run");
    }

    post.mockRejectedValueOnce(error);
    await act(async () => { await expect(submit()).rejects.toBe(error); });
    expect(result.current.unconfirmedWorkRequest).toBeUndefined();
    const [, originalBody] = post.mock.calls[0];
    if (error.detail !== "local_adapter_failed") {
      expect(post).toHaveBeenNthCalledWith(2, path, originalBody);
    }

    post.mockResolvedValueOnce({ work_item: workA, run: runA });
    await act(async () => { await submit(); });
    expect(post).toHaveBeenLastCalledWith(path, { ...payload, idempotency_key: expect.any(String) });
    expect(post).not.toHaveBeenLastCalledWith(path, originalBody);
  });

  it("keeps a bound request until another approval supplies a different key", async () => {
    const { result } = renderWorkbench();
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(workA));
    const payload = { company_id: companyId, actor_id: "human:operator" };
    const path = `/control-plane/work-items/${workA.work_item_id}/run`;
    const receipt = { work_item: workA, run: runA };
    const lostReply = new TypeError("Failed to fetch");
    const post = vi.mocked(apiClient.post)
      .mockResolvedValueOnce({ ...receipt, run: {} })
      .mockResolvedValueOnce(receipt)
      .mockRejectedValueOnce(lostReply)
      .mockResolvedValue(receipt);

    await act(async () => {
      await expect(result.current.runWorkItem(workA.work_item_id, payload, "approved-key")).rejects.toMatchObject({
        status: 200, detail: "Invalid work execution response",
      });
    });
    expect(result.current.unconfirmedWorkRequest).toBe("run");

    const callerPayload = { ...payload, idempotency_key: "caller-owned-key", input: { note: "Explicit input" } };
    await act(async () => { await result.current.runWorkItem(workA.work_item_id, callerPayload); });
    expect(post).toHaveBeenNthCalledWith(2, path, callerPayload);
    expect(result.current.unconfirmedWorkRequest).toBe("run");

    await act(async () => {
      await expect(result.current.runWorkItem(workA.work_item_id, payload)).rejects.toBe(lostReply);
    });
    expect(post).toHaveBeenNthCalledWith(3, path, { ...payload, idempotency_key: "approved-key" });
    expect(result.current.unconfirmedWorkRequest).toBe("run");

    await act(async () => { await result.current.runWorkItem(workA.work_item_id, payload, "new-approved-key"); });
    expect(post).toHaveBeenNthCalledWith(4, path, { ...payload, idempotency_key: "new-approved-key" });
    expect(result.current.unconfirmedWorkRequest).toBeUndefined();
  });

  it("keeps a late reply scoped to the original assignment", async () => {
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    let listedWork = workA;
    get.mockImplementation((path, filters) => path === "/control-plane/work-items"
      ? Promise.resolve({ work_items: [listedWork, workB], total: 2 })
      : defaultGet(path, filters));
    const post = vi.mocked(apiClient.post);
    const pending = Promise.withResolvers<never>();
    post.mockReturnValueOnce(pending.promise);
    const { result } = renderWorkbench();
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(workA));
    const payload = { company_id: companyId, actor_id: "human:operator" };
    const path = `/control-plane/work-items/${workA.work_item_id}/run`;
    const submit = (approvedKey: string) => result.current.runWorkItem(workA.work_item_id, payload, approvedKey);
    let oldRequest!: Promise<unknown>;
    act(() => {
      const completion = submit("old-assignment-key");
      expect(submit("old-assignment-key")).toBe(completion);
      oldRequest = completion.catch((error) => error);
    });

    const newAssignment = { ...workA, owner_user_id: "new-owner" };
    listedWork = newAssignment;
    act(() => result.current.refresh());
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(listedWork));
    const timeout = new ApiClientError(408, "Request timeout");
    post.mockRejectedValueOnce(timeout);
    await act(async () => { await expect(submit("new-assignment-key")).rejects.toBe(timeout); });
    expect(post).toHaveBeenNthCalledWith(2, path, { ...payload, idempotency_key: "new-assignment-key" });

    await act(async () => {
      pending.reject(new TypeError("Old assignment reply was lost"));
      await oldRequest;
    });
    expect(result.current.unconfirmedWorkRequest).toBe("run");
    expect(result.current.workItemError).toBe(timeout.detail);
    post.mockRejectedValueOnce(timeout);
    await act(async () => {
      await expect(result.current.runWorkItem(workA.work_item_id, payload)).rejects.toBe(timeout);
    });
    expect(post).toHaveBeenNthCalledWith(3, path, { ...payload, idempotency_key: "new-assignment-key" });

    listedWork = workA;
    act(() => result.current.refresh());
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(workA));
    expect(result.current.unconfirmedWorkRequest).toBeUndefined();
    listedWork = newAssignment;
    act(() => result.current.refresh());
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(newAssignment));
    expect(result.current.unconfirmedWorkRequest).toBeUndefined();
  });

  it("keeps a dependency denial without refreshing approvals", async () => {
    const error = new ApiClientError(403, "work_item_dependency_not_accepted");
    const post = vi.mocked(apiClient.post).mockRejectedValue(error);
    const get = vi.mocked(apiClient.get);
    const { result } = renderWorkbench();
    await waitFor(() => {
      expect(result.current.selectedWorkItem).toEqual(workA);
      expect(result.current.isEvidenceLoading).toBe(false);
    });
    get.mockClear();

    await act(async () => {
      await expect(result.current.runWorkItem(workA.work_item_id, executionRequest)).rejects.toBe(error);
    });

    expect(result.current.workItemError).toBe(error.detail);
    expect(get.mock.calls.map(([path]) => path)).not.toContain("/control-plane/approvals");
    expect(post).toHaveBeenCalledExactlyOnceWith(
      `/control-plane/work-items/${workA.work_item_id}/run`,
      executionRequest,
    );
  });

  it("returns reassignment failures to the editor without publishing the server text", async () => {
    const pending = Promise.withResolvers<never>();
    const post = vi.mocked(apiClient.post).mockReturnValueOnce(pending.promise);
    const request = { company_id: companyId, owner_agent_id: "dev-agent", actor_id: "human:operator" };
    const { result } = renderWorkbench();
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(workA));

    let completion!: Promise<unknown>;
    act(() => {
      completion = result.current.reassignWorkItem(workA.work_item_id, request).catch((error) => error);
    });
    expect(result.current.workItemAction).toBe(workA.work_item_id);

    const error = new ApiClientError(500, "private API error detail");
    await act(async () => {
      pending.reject(error);
      expect(await completion).toBe(error);
    });

    expect(post).toHaveBeenCalledExactlyOnceWith(
      `/control-plane/work-items/${workA.work_item_id}/reassign`, request,
    );
    expect(result.current.workItemAction).toBeUndefined();
    expect(result.current.workItemError).toBeUndefined();
  });

  it.each([
    { action: "runWorkItem", endpoint: "run", initialStatus: "ready", status: 409, detail: "work_item_owner_changed", refreshes: true },
    { action: "retryWorkItem", endpoint: "retry", initialStatus: "failed", status: 409, detail: "work_item_owner_changed", refreshes: true },
    { action: "runWorkItem", endpoint: "run", initialStatus: "ready", status: 409, detail: "invalid_work_item_transition", refreshes: false },
    { action: "retryWorkItem", endpoint: "retry", initialStatus: "failed", status: 403, detail: "work_item_owner_changed", refreshes: false },
  ] as const)("$action refreshes ownership data for $status $detail: $refreshes", async ({
    action, endpoint, initialStatus, status, detail, refreshes,
  }) => {
    const workItem = { ...workB, status: initialStatus };
    const reassigned = { ...workItem, owner_agent_id: "dev-agent" };
    const activityPath = `/control-plane/work-items/${workItem.work_item_id}/activity`;
    const originalActivity = activityFor(workItem);
    const updatedActivity = activityFor(reassigned, "work_item.reassigned");
    const originalApproval = {
      approval_id: "approval_work_b",
      company_id: companyId,
      work_item_id: workItem.work_item_id,
      source_agent_id: workItem.owner_agent_id,
      status: "pending",
    };
    let currentWorkItem: ControlPlaneWorkItem = workItem;
    readActivity.mockImplementation(async (path) => {
      if (path !== activityPath) return activityFor(workA);
      return currentWorkItem === workItem ? originalActivity : updatedActivity;
    });
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    get.mockImplementation(async (path, filters) => {
      if (path === "/control-plane/work-items") return { work_items: [workA, currentWorkItem], total: 2 };
      if (path === "/control-plane/approvals" && (filters as { work_item_id?: string } | undefined)?.work_item_id === workItem.work_item_id) {
        return { approvals: currentWorkItem === workItem ? [originalApproval] : [] };
      }
      return defaultGet(path, filters);
    });
    const error = new ApiClientError(status, detail);
    const post = vi.mocked(apiClient.post).mockRejectedValue(error);

    const { result } = renderWorkbench(true);
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(workA));
    act(() => result.current.selectWorkItem(workItem.work_item_id));
    await waitFor(() => expect(result.current.activeRunId).toBe(latestRunB.run_id));
    act(() => result.current.selectRun(runB.run_id));
    await waitFor(() => {
      expect(result.current.isEvidenceLoading).toBe(false);
      expect(result.current.artifacts).toEqual([artifactB]);
      expect(result.current.workActivity).toEqual(originalActivity.activity);
      expect(result.current.approvals).toEqual([originalApproval]);
    });
    get.mockClear();
    currentWorkItem = reassigned;

    const request = { ...executionRequest, idempotency_key: "work_b_execution" };
    await act(async () => {
      await expect(result.current[action](workItem.work_item_id, request)).rejects.toBe(error);
    });

    expect(result.current.workItemError).toBe(detail);
    expect(result.current.workItemAction).toBeUndefined();
    expect(result.current.activeWorkItemId).toBe(workItem.work_item_id);
    expect(result.current.activeRunId).toBe(runB.run_id);
    expect(post).toHaveBeenCalledExactlyOnceWith(
      `/control-plane/work-items/${workItem.work_item_id}/${endpoint}`, request,
    );
    expect(get.mock.calls.map(([path]) => path).sort()).toEqual(refreshes
      ? ["/control-plane/approvals", "/control-plane/work-items", activityPath]
      : []);
    expect(result.current.selectedWorkItem).toEqual(refreshes ? reassigned : workItem);
    expect(result.current.approvals).toEqual(refreshes ? [] : [originalApproval]);
    expect(result.current.workActivity).toEqual(refreshes ? updatedActivity.activity : originalActivity.activity);
  });

  it("refreshes scoped evidence when a pending work approval is stale", async () => {
    const approval = {
      approval_id: "apr_work_a",
      company_id: companyId,
      work_item_id: workA.work_item_id,
      status: "pending",
      metadata: { execution_namespace: "work_item_run" },
    };
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    const reassigned = { ...workA, owner_user_id: "current-user" };
    let currentWork = workA;
    readActivity.mockResolvedValue(activityFor(reassigned, "work_item.reassigned"));
    get.mockImplementation(async (path, filters) => {
      if (path === "/control-plane/approvals") return { approvals: [approval] };
      if (path === "/control-plane/work-items") return { work_items: [currentWork, workB], total: 2 };
      return defaultGet(path, filters);
    });
    const error = new ApiClientError(409, "work_item_owner_changed");
    const post = vi.mocked(apiClient.post).mockRejectedValue(error);
    const { result } = renderWorkbench(false);
    await waitFor(() => expect(result.current.approvals).toEqual([approval]));
    expect(readActivity).not.toHaveBeenCalled();
    get.mockClear();
    currentWork = reassigned;

    await act(async () => expect(result.current.approveApproval(approval.approval_id)).rejects.toBe(error));

    expect(post).toHaveBeenCalledExactlyOnceWith("/control-plane/approvals/apr_work_a/approve", {
      resolved_by: "human:operator",
    });
    expect(get.mock.calls.map(([path]) => path).sort()).toEqual([
      "/control-plane/approvals",
      "/control-plane/work-items",
      "/control-plane/work-items/work_a/activity",
    ]);
    expect(get).toHaveBeenCalledWith(
      "/control-plane/work-items/work_a/activity", expect.objectContaining({ company_id: companyId }),
    );
    expect(result.current.selectedWorkItem).toEqual(reassigned);
    expect(result.current.approvals).toEqual([approval]);
    expect(result.current.approvalActionId).toBeUndefined();
  });

  it.each([true, false])("refreshes the original review scope after selection changes (activity shown: %s)", async (showActivity) => {
    const otherWork = { ...workB, company_id: "company_2" };
    const approvalA = {
      approval_id: "apr_work_a",
      company_id: workA.company_id,
      work_item_id: workA.work_item_id,
      status: "pending",
      metadata: { execution_namespace: "work_item_run" },
    };
    const approvalB = {
      ...approvalA,
      approval_id: "apr_work_b",
      company_id: otherWork.company_id,
      work_item_id: otherWork.work_item_id,
    };
    const activityB = activityFor(otherWork);
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    get.mockImplementation(async (path, filters) => {
      if (path === "/control-plane/work-items") return { work_items: [workA, otherWork], total: 2 };
      if (path === "/control-plane/approvals") {
        const { work_item_id } = filters as { work_item_id: string };
        return { approvals: [work_item_id === workA.work_item_id ? approvalA : approvalB] };
      }
      return defaultGet(path, filters);
    });
    readActivity.mockImplementation(async (path) =>
      path.endsWith("/work_a/activity") ? activityFor(workA) : activityB,
    );
    const pending = Promise.withResolvers<never>();
    const post = vi.mocked(apiClient.post).mockReturnValue(pending.promise);
    const { result } = renderWorkbench(showActivity);
    await waitFor(() => expect(result.current.approvals).toEqual([approvalA]));

    let completion!: Promise<unknown>;
    act(() => {
      completion = result.current.approveApproval(approvalA.approval_id).catch((error: unknown) => error);
    });
    act(() => result.current.selectWorkItem(otherWork.work_item_id));
    await waitFor(() => {
      expect(result.current.selectedWorkItem).toEqual(otherWork);
      expect(result.current.approvals).toEqual([approvalB]);
      expect(result.current.workActivity).toEqual(showActivity ? activityB.activity : []);
    });
    get.mockClear();

    const conflict = new ApiClientError(409, "work_item_owner_changed");
    await act(async () => {
      pending.reject(conflict);
      expect(await completion).toBe(conflict);
    });

    expect(post).toHaveBeenCalledExactlyOnceWith("/control-plane/approvals/apr_work_a/approve", {
      resolved_by: "human:operator",
    });
    expect(result.current.selectedWorkItem).toEqual(otherWork);
    expect(result.current.approvals).toEqual([approvalB]);
    expect(result.current.workActivity).toEqual(showActivity ? activityB.activity : []);
    expect(result.current.approvalActionId).toBeUndefined();
    expect(get).toHaveBeenCalledWith("/control-plane/work-items", expect.objectContaining({ goal_id: goal.goal_id }));
    expect.soft(get.mock.calls.filter(([path]) => path === "/control-plane/approvals")).toEqual([
      ["/control-plane/approvals", { company_id: workA.company_id, work_item_id: workA.work_item_id, limit: 50 }],
    ]);
    expect(get.mock.calls.filter(([path]) => path.endsWith("/activity"))).toEqual([
      ["/control-plane/work-items/work_a/activity", { company_id: workA.company_id, limit: 100 }],
    ]);
  });

  it("keeps the budget summary scoped to the selected run", async () => {
    const usagePath = "/control-plane/budgets/usage";
    const previous = Promise.withResolvers<ControlPlaneBudgetUsageListResponse>();
    const selected = Promise.withResolvers<ControlPlaneBudgetUsageListResponse>();
    const failed = Promise.withResolvers<ControlPlaneBudgetUsageListResponse>();
    let selectedResponse = selected.promise;
    function usageFor(run: ControlPlaneAgentRun, ...costs: number[]): ControlPlaneBudgetUsageListResponse {
      return {
        usage: costs.map((cost_usd, index) => ({
          usage_id: `${run.run_id}_${index}`,
          company_id: run.company_id,
          budget_id: "policy_1",
          cost_usd,
          model: "executor",
          input_tokens: 0,
          output_tokens: 0,
          run_id: run.run_id,
          trace_id: run.trace_id,
          metadata: { cost_is_estimate: true },
          created_at: createdAt,
        })),
      };
    }

    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    get.mockImplementation(async (path, filters) => {
      if (path !== usagePath) return defaultGet(path, filters);
      const { run_id } = (filters ?? {}) as { run_id?: string };
      if (run_id === runA.run_id) return usageFor(runA, 0.02);
      if (run_id === latestRunB.run_id) return previous.promise;
      if (run_id === runB.run_id) return selectedResponse;
      throw new Error(`Unexpected budget usage run ${run_id}`);
    });

    const { result } = renderWorkbench();
    const noCost = { costUsd: null, costIsEstimate: false };
    const selectedCost = { costUsd: "0.0001145", costIsEstimate: true };
    await waitFor(() => expect(result.current.summary).toMatchObject({ costUsd: "0.02", costIsEstimate: true }));

    act(() => result.current.selectWorkItem(workB.work_item_id));
    await waitFor(() => expect(get).toHaveBeenCalledWith(usagePath, { run_id: latestRunB.run_id, limit: 50 }));
    expect(result.current.summary).toMatchObject(noCost);
    act(() => result.current.selectRun(runB.run_id));
    await waitFor(() => expect(get).toHaveBeenCalledWith(usagePath, { run_id: runB.run_id, limit: 50 }));
    expect(result.current.activeRunId).toBe(runB.run_id);
    expect(result.current.isEvidenceLoading).toBe(true);
    expect(result.current.summary).toMatchObject(noCost);

    await act(async () => {
      selected.resolve(usageFor(runB, 0.000039, 0.00003775, 0.00003775));
    });
    expect(result.current.summary).toMatchObject(selectedCost);
    await act(async () => {
      previous.resolve(usageFor(latestRunB, 0.05));
    });
    expect(result.current.summary).toMatchObject(selectedCost);

    get.mockClear();
    selectedResponse = failed.promise;
    act(() => result.current.refresh());
    await waitFor(() => expect(get).toHaveBeenCalledWith(usagePath, { run_id: runB.run_id, limit: 50 }));
    const error = new Error("Budget usage read failed");
    await act(async () => {
      failed.reject(error);
    });
    expect(result.current.error).toBe(error);
    expect(result.current.activeRunId).toBe(runB.run_id);
    expect(result.current.summary).toMatchObject(noCost);
  });

  it("keeps the selection and reviewed receipt after a late review succeeds", async () => {
    const { result, request, completion, selectWorkB } = await startReview();
    await selectWorkB();
    const refreshedWork = {
      ...reviewReply.work_item,
      metadata: { ...reviewReply.work_item.metadata, acceptance_id: "acc_other_operator" },
    };
    const get = vi.mocked(apiClient.get);
    const defaultGet = get.getMockImplementation()!;
    get.mockImplementation(async (path, filters) => path === "/control-plane/work-items"
      ? { work_items: [refreshedWork, workB], total: 2 }
      : defaultGet(path, filters));

    await act(async () => {
      request.resolve(reviewReply);
      await completion;
    });

    expect(result.current.activeWorkItemId).toBe(workB.work_item_id);
    expect(result.current.selectedRunId).toBe(runB.run_id);
    expect(result.current.activeRunId).toBe(runB.run_id);
    expect(result.current.artifacts).toEqual([artifactB]);
    expect(result.current.reviewedAcceptance).toBeUndefined();

    act(() => result.current.selectWorkItem(workA.work_item_id));
    await waitFor(() => expect(result.current.selectedWorkItem).toEqual(refreshedWork));
    expect(result.current.reviewedAcceptance).toEqual({
      acceptanceId: reviewReply.acceptance.acceptance_id,
      artifactId: artifactA.artifact_id,
    });
  });

  it("clears the reviewed receipt when the reply identifies a different artifact", async () => {
    const { result, request, completion } = await startReview();

    await act(async () => {
      request.resolve({
        ...reviewReply,
        acceptance: { ...reviewReply.acceptance, artifact_id: artifactB.artifact_id },
      });
      await completion;
    });

    expect(result.current.activeWorkItemId).toBe(workA.work_item_id);
    expect(result.current.reviewedAcceptance).toBeNull();
  });

  it.each([
    { work: workB, expectedError: undefined },
    { work: workA, expectedError: "artifact_not_found" },
  ])("scopes review errors when $work.work_item_id is selected", async ({ work, expectedError }) => {
    const { result, request, completion, selectWorkB } = await startReview();
    if (work === workB) await selectWorkB();
    const error = new Error("artifact_not_found");

    await act(async () => {
      const rejection = expect(completion).rejects.toBe(error);
      request.reject(error);
      await rejection;
    });

    expect(result.current.activeWorkItemId).toBe(work.work_item_id);
    expect(result.current.workItemError).toBe(expectedError);
  });

  it.each(["work_a", "work_b"])("keeps the other review pending when %s finishes first", async (first) => {
    const { result, request, completion, selectWorkB } = await startReview();
    await selectWorkB();
    act(() => result.current.selectRun(latestRunB.run_id));
    await waitFor(() => expect(result.current.artifacts).toEqual([latestArtifactB]));
    const second = Promise.withResolvers<ReviewResult>();
    vi.mocked(apiClient.post).mockReturnValueOnce(second.promise);
    let finished!: Promise<void>;
    act(() => {
      finished = result.current.acceptWorkItemArtifact(workB.work_item_id, {
        ...review, artifact_id: latestArtifactB.artifact_id,
      });
    });
    const failA = () => act(async () => {
      request.reject(new Error("review A failed"));
      await expect(completion).rejects.toThrow("review A failed");
    });
    const acceptB = () => act(async () => {
      second.resolve({ work_item: workB, acceptance: { artifact_id: latestArtifactB.artifact_id } });
      await finished;
    });
    if (first === "work_a") {
      await failA();
      expect(result.current.workItemAction).toBe(workB.work_item_id);
      expect(result.current.workItemError).toBeUndefined();
      await acceptB();
    } else {
      await acceptB();
      act(() => result.current.selectWorkItem(workA.work_item_id));
      expect(result.current.workItemAction).toBe(workA.work_item_id);
      await failA();
      expect(result.current.workItemError).toBe("review A failed");
    }
    expect(result.current.workItemAction).toBeUndefined();
  });
});
