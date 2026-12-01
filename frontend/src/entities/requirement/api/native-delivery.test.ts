import { beforeEach, describe, expect, it, vi } from "vitest";

import type { ControlPlaneAgentRun, ControlPlaneWorkItemRunResult } from "@/entities/control-plane";
import { apiClient } from "@/lib/api/client";
import {
  confirmNativeDelivery,
  getNativeDeliveryReview,
  queueNativeDelivery,
  readNativeIntakeResponse,
  readNativeIntakeRun,
} from "./native-delivery";

vi.mock("@/lib/api/client", () => ({ apiClient: { get: vi.fn(), put: vi.fn(), post: vi.fn() } }));

const scope = { company_id: "cmp_native", goal_id: "goal_native", work_item_id: "work_native" };
const binding = { control_plane_run_id: "run_native", native_request_hash: "a".repeat(64) };
const intake = {
  adapter: "http",
  status: "recorded",
  native_request_hash: binding.native_request_hash,
  response: { native_result: { requirement_ids: ["req_native", "req_native"] } },
};
const run = {
  ...scope, run_id: "run_native", agent_id: "requirement-manager", status: "succeeded",
} as const;
const event = {
  event_type: "agent.wakeup-completed",
  source_agent: "requirement-manager",
  payload: { ...run, output: intake },
};
const review = {
  ...scope,
  requirement_id: "req_native", title: "Native requirement", description: "Recorded requirement text",
  status: "confirmed", confirmed_by: "operator", requirement_hash: "b".repeat(64),
  native_intake: binding,
};
const command = {
  ...scope, project_id: 7, wp_id: 19, reason: "Reviewed the confirmation",
  requirement_hash: review.requirement_hash, native_intake: binding,
};

describe("native requirement delivery contracts", () => {
  beforeEach(() => vi.clearAllMocks());

  it("accepts only scoped HTTP records from the command response and durable run", () => {
    const saved = { ...run, output_events: [event] } as unknown as ControlPlaneAgentRun;
    const result = { run: saved, output: intake } as ControlPlaneWorkItemRunResult;
    const expected = { binding, requirementIds: ["req_native"] };

    expect(readNativeIntakeResponse(result, scope)).toEqual(expected);
    expect(readNativeIntakeRun(saved, scope)).toEqual(expected);
    expect(readNativeIntakeRun(saved, { ...scope, work_item_id: "different-work" })).toBeUndefined();
    expect(readNativeIntakeRun({ ...saved, output_events: [{ ...event, payload: { ...event.payload, goal_id: "different-goal" } }] }, scope)).toBeUndefined();
    expect(readNativeIntakeResponse({ ...result, run: { run_id: "run_native" } }, scope)).toBeUndefined();
    expect(readNativeIntakeResponse({ ...result, output: { ...intake, native_request_hash: "0".repeat(64) } }, scope)).toBeUndefined();
    expect(readNativeIntakeResponse({ ...result, output: { ...intake, response: {
      native_result: { requirement_ids: ["other_requirement"] },
    } } }, scope)).toBeUndefined();
  });

  it.each([
    { ...intake, adapter: "builtin" },
    { ...intake, status: "failed" },
    { ...intake, native_request_hash: undefined },
    { ...intake, response: { native_result: { requirement_ids: [] } } },
    { ...intake, response: { native_result: { requirement_ids: ["../unrelated"] } } },
  ])("excludes unverified output", (output) => {
    expect(
      readNativeIntakeRun({ ...run, output_events: [{ ...event, payload: { ...run, output } }] } as unknown as ControlPlaneAgentRun, scope),
    ).toBeUndefined();
  });

  it("binds review to the scoped run and rejects a different requirement, company, or run", async () => {
    vi.mocked(apiClient.get).mockResolvedValueOnce(review);
    expect(await getNativeDeliveryReview("req_native", scope, binding)).toMatchObject({
      requirement_id: "req_native", native_intake: binding,
    });
    expect(apiClient.get).toHaveBeenCalledWith("/requirements/req_native/delivery-review", {
      control_plane_run_id: "run_native", goal_id: scope.goal_id, work_item_id: scope.work_item_id,
    });
    for (const wrong of [
      { ...review, requirement_id: "other_requirement" },
      { ...review, company_id: "other_company" },
      { ...review, native_intake: { ...binding, control_plane_run_id: "other_run" } },
      { ...review, native_intake: { ...binding, native_request_hash: "0".repeat(64) } },
    ]) {
      vi.mocked(apiClient.get).mockResolvedValueOnce(wrong);
      await expect(getNativeDeliveryReview("req_native", scope, binding)).rejects.toThrow("Unbound");
    }
  });

  it("confirms only the reviewed snapshot with the authenticated response", async () => {
    const body = { ...scope, requirement_hash: review.requirement_hash, native_intake: binding };
    vi.mocked(apiClient.put).mockResolvedValueOnce(review);
    await confirmNativeDelivery("req_native", body);
    expect(apiClient.put).toHaveBeenCalledWith("/requirements/req_native/delivery-confirm", body);

    for (const invalid of [
      { ...review, confirmed_by: null },
      { ...review, status: "pending" },
      { ...review, requirement_hash: "0".repeat(64) },
    ]) {
      vi.mocked(apiClient.put).mockResolvedValueOnce(invalid);
      await expect(confirmNativeDelivery("req_native", body)).rejects.toThrow("Unbound");
    }
  });

  it("passes the exact reviewed hashes and only accepts a matching queued receipt", async () => {
    const queued = { ...review, ...command, event_id: "evt_native", status: "queued_for_decomposition" };
    vi.mocked(apiClient.post).mockResolvedValueOnce(queued);
    await queueNativeDelivery("req_native", command);
    expect(apiClient.post).toHaveBeenCalledWith("/requirements/req_native/delivery-handoff", command);
    vi.mocked(apiClient.post).mockResolvedValueOnce({ ...queued, work_item_id: "other_work" });
    await expect(queueNativeDelivery("req_native", command)).rejects.toThrow("Unbound");
    vi.mocked(apiClient.post).mockResolvedValueOnce({ ...queued, native_intake: { ...binding, native_request_hash: "0".repeat(64) } });
    await expect(queueNativeDelivery("req_native", command)).rejects.toThrow("Unbound");
  });
});
