import { afterEach, describe, expect, it, vi } from "vitest";

import { apiClient } from "@/lib/api/client";
import { inspectParentDelivery } from "./parent-delivery";

vi.mock("@/lib/api/client", () => ({ apiClient: { get: vi.fn(), post: vi.fn() } }));

const scope = { company_id: "cmp", goal_id: "goal", work_item_id: "work", intake_run_id: "intake", parent_wp_id: 902 };
const view = {
  ...scope, status: "pending_approval", delivery_run_id: null, wbs_approval_id: "apr_wbs",
  dev_handoff_event_id: null, children: [], child_wp_ids: [], evidence_artifact_id: null, evidence_artifact_hash: null,
};
const selectors = { company_id: "cmp", intake_run_id: "intake", parent_wp_id: 902 };
const path = "/control-plane/work-items/work/delivery";
afterEach(() => vi.resetAllMocks());

describe("native parent delivery", () => {
  it("uses the bound selectors on reads and both operator commands", async () => {
    vi.mocked(apiClient.get).mockResolvedValue(view);
    vi.mocked(apiClient.post).mockResolvedValue(view);
    expect(await inspectParentDelivery(scope)).toEqual(view);
    expect(apiClient.get).toHaveBeenCalledWith(path, selectors);
    for (const command of ["start", "complete"] as const) {
      expect(await inspectParentDelivery(scope, command)).toEqual(view);
      expect(apiClient.post).toHaveBeenCalledWith(`${path}/${command}`, selectors);
    }
  });

  it.each(Object.keys(scope) as (keyof typeof scope)[])("refuses a mismatched %s", async (key) => {
    vi.mocked(apiClient.get).mockResolvedValue({ ...view, [key]: key === "parent_wp_id" ? 903 : "another" });
    await expect(inspectParentDelivery(scope)).rejects.toThrow("Unbound parent delivery.");
  });
});
