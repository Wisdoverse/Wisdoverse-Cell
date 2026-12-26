import { describe, expect, it } from "vitest";

import type { ControlPlaneBudgetUsage } from "@/entities/control-plane";

import { summarizeControlPlaneWorkbench } from "./use-control-plane-workbench";

function usageRow(
  usageId: string,
  overrides: Partial<ControlPlaneBudgetUsage> = {},
): ControlPlaneBudgetUsage {
  return {
    usage_id: usageId,
    company_id: "company_1",
    budget_id: "policy_1",
    cost_usd: 0.02,
    model: "executor",
    input_tokens: 0,
    output_tokens: 0,
    run_id: "run_1",
    trace_id: "trace_1",
    metadata: { execution_id: "execution_1" },
    created_at: "2026-12-25T00:00:00Z",
    ...overrides,
  };
}

function summarize(usage?: ControlPlaneBudgetUsage[]) {
  return summarizeControlPlaneWorkbench({
    goals: undefined,
    workItems: undefined,
    approvals: undefined,
    budgetUsage: usage && { usage },
  });
}

describe("summarizeControlPlaneWorkbench cost", () => {
  it("counts a charge shared by two policies once and preserves both rows", () => {
    const usage = [
      usageRow("usage_1"),
      usageRow("usage_2", { budget_id: "policy_2" }),
    ];

    const { costUsd } = summarize(usage);

    expect(usage.map((row) => row.usage_id)).toEqual(["usage_1", "usage_2"]);
    expect(costUsd).toBeCloseTo(0.02, 8);
  });

  const lowerCharge = usageRow("usage_1", {
    metadata: { execution_id: "execution_1", charged_ceiling: true },
  });
  const higherCharge = usageRow("usage_2", {
    budget_id: "policy_2",
    cost_usd: 0.03,
  });
  const independentCharge = usageRow("usage_3", {
    cost_usd: 0.01,
    metadata: { cost_is_estimate: true },
  });

  it.each([
    { order: "forward", usage: [lowerCharge, higherCharge, independentCharge] },
    { order: "reverse", usage: [independentCharge, higherCharge, lowerCharge] },
  ])(
    "adds the maximum execution charge and the independent charge in $order order",
    ({ usage }) => {
      expect(summarize(usage).costUsd).toBeCloseTo(0.04, 8);
    },
  );

  it("counts the same execution ID separately in distinct runs", () => {
    const usage = [usageRow("usage_1"), usageRow("usage_2", { run_id: "run_2" })];

    expect(summarize(usage).costUsd).toBeCloseTo(0.04, 8);
  });

  it("distinguishes missing data and empty usage from an explicit zero", () => {
    expect(summarize().costUsd).toBeNull();
    expect(summarize([]).costUsd).toBeNull();
    expect(summarize([usageRow("usage_1", { cost_usd: 0 })]).costUsd).toBe(0);
  });

  it.each([{ charged_ceiling: true }, { cost_is_estimate: true }])("preserves an estimate from any policy row (%j)", (flags) => {
    const estimated = usageRow("usage_2", {
      budget_id: "policy_2",
      metadata: { execution_id: "execution_1", ...flags },
    });
    expect(summarize([estimated, higherCharge])).toMatchObject({ costUsd: 0.03, costIsEstimate: true });
  });

  it("flags a full page as potentially incomplete before merging policy rows", () => {
    const rows = Array.from({ length: 50 }, (_, index) => usageRow(String(index)));
    expect(summarize(rows.slice(1))).toMatchObject({ costUsd: 0.02, costMayBePartial: false });
    expect(summarize(rows)).toMatchObject({ costUsd: 0.02, costMayBePartial: true });
  });
});
