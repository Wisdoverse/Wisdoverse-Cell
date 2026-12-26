import { act, renderHook, waitFor } from "@testing-library/react";
import { SWRConfig } from "swr";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type {
  acceptControlPlaneWorkItemArtifact,
  ControlPlaneAgentRun,
  ControlPlaneArtifact,
  ControlPlaneArtifactFilters,
  ControlPlaneGoal,
  ControlPlaneRunFilters,
  ControlPlaneWorkItem,
  ControlPlaneWorkItemAcceptRequest,
} from "@/entities/control-plane";
import { apiClient } from "@/lib/api/client";

import { useControlPlaneWorkbench } from "./use-control-plane-workbench";

vi.mock("@/lib/api/client", () => ({
  apiClient: { get: vi.fn(), post: vi.fn() },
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

async function startReview() {
  const { result } = renderHook(useControlPlaneWorkbench, {
    wrapper: ({ children }) => (
      <SWRConfig value={{ provider: () => new Map(), revalidateOnFocus: false }}>
        {children}
      </SWRConfig>
    ),
  });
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

describe("useControlPlaneWorkbench artifact review", () => {
  beforeEach(() => {
    vi.mocked(apiClient.post).mockReset();
    vi.mocked(apiClient.get).mockImplementation(async (path, filters) => {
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

  it("keeps the selected work, run, and artifacts after a late review succeeds", async () => {
    const { result, request, completion, selectWorkB } = await startReview();
    await selectWorkB();

    await act(async () => {
      request.resolve({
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
      });
      await completion;
    });

    expect(result.current.activeWorkItemId).toBe(workB.work_item_id);
    expect(result.current.selectedRunId).toBe(runB.run_id);
    expect(result.current.activeRunId).toBe(runB.run_id);
    expect(result.current.artifacts).toEqual([artifactB]);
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
