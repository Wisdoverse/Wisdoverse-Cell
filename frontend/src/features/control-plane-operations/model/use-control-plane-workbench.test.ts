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
    expect(costUsd).toBe("0.02");
  });

  const independentTotal = "9.99999999999999999e-7";
  it.each([
    ["company_1", "run_1", "execution_1", "8.99999999999999999e-7"],
    ["company_1", "run_1", "execution_2", independentTotal],
    ["company_1", "run_2", "execution_1", independentTotal],
    ["company_1", "run_2", "execution_2", independentTotal],
    ["company_2", "run_1", "execution_1", independentTotal],
    ["company_2", "run_1", "execution_2", independentTotal],
    ["company_2", "run_2", "execution_1", independentTotal],
    ["company_2", "run_2", "execution_2", independentTotal],
  ] as const)(
    "sums every charge order for %s, %s and %s",
    (companyId, runId, executionId, total) => {
      const charges = [
        usageRow("usage_1", {
          cost_usd: 1e-7,
          metadata: { execution_id: "execution_1", charged_ceiling: true },
        }),
        usageRow("usage_2", {
          company_id: companyId,
          budget_id: "policy_2",
          cost_usd: 8.9e-7,
          run_id: runId,
          metadata: { execution_id: executionId },
        }),
        usageRow("usage_3", {
          cost_usd: 9.999999999999999e-9,
          metadata: { cost_is_estimate: true },
        }),
      ];
      for (const order of [[0, 1, 2], [0, 2, 1], [1, 0, 2], [1, 2, 0], [2, 0, 1], [2, 1, 0]]) {
        const usage = order.map((index) => charges[index]);
        const originalOrder = usage.map(({ usage_id }) => usage_id);

        expect(summarize(usage).costUsd, originalOrder.join(", ")).toBe(total);
        expect(usage.map(({ usage_id }) => usage_id)).toEqual(originalOrder);
      }
    },
  );

  it("counts the same execution ID separately in distinct runs", () => {
    const usage = [usageRow("usage_1"), usageRow("usage_2", { run_id: "run_2" })];

    expect(summarize(usage).costUsd).toBe("0.04");
  });

  it.each([
    { name: "larger charge first", charges: [0.000039, 0.00003775, 0.00003775], total: "0.0001145" },
    { name: "larger charge in the middle", charges: [0.00003775, 0.000039, 0.00003775], total: "0.0001145" },
    { name: "larger charge last", charges: [0.00003775, 0.00003775, 0.000039], total: "0.0001145" },
    { name: "at the display floor", charges: [1e-7, 8.9e-7, 1e-8], total: "0.000001" },
    { name: "below the display floor", charges: [1e-7, 8.9e-7], total: "9.9e-7" },
    { name: "tenths of a dollar", charges: [0.1, 0.2], total: "0.3" },
    { name: "beyond binary range", charges: [Number.MAX_VALUE, Number.MAX_VALUE], total: "3.5953862697246314e+308" },
  ])("sums independent selected-run charges exactly ($name)", ({ charges, total }) => {
    const usage = charges.map((costUsd, index) =>
      usageRow(`usage_${index}`, {
        cost_usd: costUsd,
        metadata: { execution_id: `execution_${index}` },
      }),
    );

    expect(summarize(usage).costUsd).toBe(total);
  });

  it.each([
    [9.9e-7, "9.99999999999999999e-7"],
    [0.00011449, "0.000114499999999999999999"],
  ] as const)("keeps a sum just below a display boundary for %s", (amount, total) => {
    const usage = [amount, 9.999999999999999e-9].map((cost_usd, i) =>
      usageRow(String(i), { cost_usd, metadata: {} }),
    );
    expect(summarize(usage).costUsd).toBe(total);
  });

  it("distinguishes missing data and empty usage from an explicit zero", () => {
    expect(summarize().costUsd).toBeNull();
    expect(summarize([]).costUsd).toBeNull();
    expect(summarize([usageRow("usage_1", { cost_usd: 0 })]).costUsd).toBe("0");
  });

  const higherCharge = usageRow("usage_2", {
    budget_id: "policy_2",
    cost_usd: 0.03,
  });
  it.each([{ charged_ceiling: true }, { cost_is_estimate: true }])("preserves an estimate from any policy row (%j)", (flags) => {
    const estimated = usageRow("usage_2", {
      budget_id: "policy_2",
      metadata: { execution_id: "execution_1", ...flags },
    });
    expect(summarize([estimated, higherCharge])).toMatchObject({ costUsd: "0.03", costIsEstimate: true });
  });

  it("flags a full page as potentially incomplete before merging policy rows", () => {
    const rows = Array.from({ length: 50 }, (_, index) => usageRow(String(index)));
    expect(summarize(rows.slice(1))).toMatchObject({ costUsd: "0.02", costMayBePartial: false });
    expect(summarize(rows)).toMatchObject({ costUsd: "0.02", costMayBePartial: true });
  });
});
