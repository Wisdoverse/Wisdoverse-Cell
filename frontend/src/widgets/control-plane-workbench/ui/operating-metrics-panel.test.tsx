import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const metricsHook = vi.hoisted(() => vi.fn());
const leases = vi.hoisted(() => vi.fn(() => ({ data: { items: [], next_cursor: null } })));
vi.mock("@/entities/control-plane", () => ({
  useControlPlaneOperatingMetrics: metricsHook,
  useUnresolvedExecutions: leases,
}));
vi.mock("next-intl", () => ({
  useLocale: () => "en",
  useTranslations: () => (key: string, values?: Record<string, unknown>) =>
    values ? `${key} ${JSON.stringify(values)}` : key,
}));

import type { ControlPlaneOperatingMetrics } from "@/entities/control-plane";
import { OperatingMetricsPanel } from "./operating-metrics-panel";

const legacyCosts = {
  accepted_outcome_count: 4, full_cost_usd_total: 0.12, full_cost_usd_per_accepted_outcome: 0.03,
  full_cost_basis: "max reported or deduped", run_reported_cost_usd_total: 0.11, deduplicated_budget_usage_usd_total: 0.12,
  failed_run_reported_cost_usd: 0.09, failed_run_budget_charges_usd: 0.11, estimated_ceiling_usd_total: 8,
  estimated_ceiling_usd_per_accepted_outcome: 2, estimated_execution_count: 10,
  unestimated_execution_count: 2, budget_usage_run_coverage: 9, run_cost_coverage: 7, unmetered_run_count: 3,
};
const costs = { ...legacyCosts, charged_ceiling_usd_total: 0.1, charged_ceiling_charge_count: 1 };

const metrics: ControlPlaneOperatingMetrics = {
  company_id: "company-private",
  as_of_utc: "2026-10-01T12:00:00Z",
  export_policy: { retention_days: 90, applies_to: "exported snapshots" },
  runs: { total: 12, by_status: { succeeded: 8, failed: 2, running: 2 }, success_rate: 0.8, adapter_errors: 1 },
  queue_delay: { p95_seconds: 3.25, sample_size: 8, sample_limit: 1000, sampled_work_items: 10, excluded_without_run: 2, source: "created to first run" },
  approvals: { pending: 2, oldest_pending_age_seconds: 540 },
  costs,
  unresolved_execution_leases: { count: 1, oldest_age_seconds: 600 },
  pending_outbox: { count: 3, oldest_age_seconds: 120 },
};

describe("OperatingMetricsPanel", () => {
  beforeEach(() => metricsHook.mockReset().mockReturnValue({ data: metrics, isLoading: false }));

  it("uses the resolved metrics company and closes the list when that company changes", () => {
    const { rerender } = render(<OperatingMetricsPanel />);
    const open = () => screen.getByRole("button", { name: "viewRecovery" });
    fireEvent.click(open());
    expect(leases.mock.lastCall?.at(0)).toBe(metrics.company_id);
    metricsHook.mockReturnValue({ data: { ...metrics, company_id: "another" } });
    rerender(<OperatingMetricsPanel companyId="another" />);
    expect(open()).toBeVisible();
    expect(screen.queryByText("noExecutionsOnPage")).not.toBeInTheDocument();
    fireEvent.click(open());
    expect(leases.mock.lastCall?.at(0)).toBe("another");
    metricsHook.mockReturnValue({ data: metrics, error: new Error("unavailable") });
    rerender(<OperatingMetricsPanel companyId="another" />);
    expect(screen.queryByRole("button", { name: "hideRecovery" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "viewRecovery" })).not.toBeInTheDocument();
  });

  it("shows queue sampling, outcomes, costs, and coverage without leaking IDs", () => {
    render(<OperatingMetricsPanel companyId="company-private" />);
    expect(metricsHook).toHaveBeenCalledWith("company-private");
    expect(screen.getByText(/queueSample.*"size":8.*"sampled":10.*"cap":1000.*"excluded":2/)).toBeInTheDocument();
    expect(screen.getByText("acceptedOutcomes")).toBeInTheDocument();
    expect(screen.getByText(/allAttemptCost.*"cost":"\$0\.12"/)).toBeInTheDocument();
    expect(screen.getByText(/estimatedCharges.*"amount":"\$0\.10"/)).toHaveTextContent(/"count":"?1"?[,}]/);
    expect(screen.getByText(/unmeteredOfRuns.*"unmetered":"3".*"total":"12"/)).toBeInTheDocument();
    expect(screen.getByText("unresolvedLeases")).toBeInTheDocument();
    expect(screen.getByText("pendingOutbox")).toBeInTheDocument();
    expect(screen.queryByText("company-private")).not.toBeInTheDocument();
  });

  it.each([
    ["no successes", 0, 10000, 0, "0%"],
    ["one success", 1, 9999, 0.0001, "<0.1%"],
    ["one failure", 9999, 1, 0.9999, ">99.9%"],
    ["all successes", 10000, 0, 1, "100%"],
    ["no terminal runs", 0, 0, null, "unknown"],
  ] as const)("shows the terminal run success rate with %s", (_label, succeeded, failed, rate, display) => {
    const runs = {
      total: succeeded + failed + 2000,
      by_status: { succeeded, failed, running: 2000 },
      success_rate: rate,
      adapter_errors: 0,
    };
    metricsHook.mockReturnValue({ data: { ...metrics, runs }, isLoading: false });
    render(<OperatingMetricsPanel companyId={metrics.company_id} />);
    const card = within(screen.getByText("runSuccess").parentElement!);
    expect(card.getByText(display, { exact: true })).toBeInTheDocument();
  });

  it.each([
    ["a company switch", "another", undefined],
    ["a failed read", metrics.company_id, new Error("read failed")],
  ] as const)("hides cached metrics and recovery during %s until a valid refresh", (_label, companyId, error) => {
    const cachedMetrics = {
      ...metrics,
      work_items: { attempted: 2, accepted: 1, acceptance_rate: 0.5, rejected: 0, failed: 1, cancelled: 0, approval_blocked: 0 },
    };
    const cards = [
      "queueP95", "pendingApprovals", "runSuccess", "acceptedOutcomes",
      "unmeteredCoverage", "unresolvedLeases", "pendingOutbox", "goalAcceptance",
    ];
    const displayedCards = () => cards.filter((label) => screen.queryByText(label));
    metricsHook.mockReturnValue({ data: cachedMetrics, isLoading: false });
    const { rerender } = render(<OperatingMetricsPanel companyId={metrics.company_id} />);
    expect(displayedCards()).toEqual(cards);
    fireEvent.click(screen.getByRole("button", { name: "viewRecovery" }));

    metricsHook.mockReturnValue({ data: cachedMetrics, isLoading: false, error });
    rerender(<OperatingMetricsPanel companyId={companyId} />);
    expect(screen.queryByRole("button", { name: /^(view|hide)Recovery$/ })).not.toBeInTheDocument();
    expect(displayedCards()).toEqual([]);

    const runs = { ...metrics.runs, by_status: { succeeded: 9, failed: 1, running: 2 }, success_rate: 0.9 };
    metricsHook.mockReturnValue({ data: { ...cachedMetrics, company_id: companyId, runs }, isLoading: false });
    rerender(<OperatingMetricsPanel companyId={companyId} />);
    expect(displayedCards()).toEqual(cards);
    expect(within(screen.getByText("runSuccess").parentElement!).getByText("90%", { exact: true })).toBeVisible();
    expect(screen.getByRole("button", { name: "viewRecovery" })).toBeVisible();
  });

  it.each([
    [0, "0%"], [1, "<0.1%"], [9999, ">99.9%"], [10000, "100%"],
  ] as const)("distinguishes %i acceptances in 10,000 attempts", (accepted, display) => {
    const work_items = {
      attempted: 10000, accepted, acceptance_rate: accepted / 10000,
      rejected: 0, failed: 0, cancelled: 0, approval_blocked: 0,
    };
    metricsHook.mockReturnValue({ data: { ...metrics, work_items }, isLoading: false });
    render(<OperatingMetricsPanel companyId="company-private" />);
    const card = within(screen.getByText("goalAcceptance").parentElement!);
    expect(card.getByText(display, { exact: true })).toBeInTheDocument();
  });

  it("renders null metric values as unknown rather than zero", () => {
    metricsHook.mockReturnValue({
      data: {
        ...metrics,
        queue_delay: { ...metrics.queue_delay, p95_seconds: null },
        approvals: { pending: 0, oldest_pending_age_seconds: null },
        runs: { ...metrics.runs, total: 0, success_rate: null },
        work_items: { attempted: 0, accepted: 0, acceptance_rate: null, rejected: 0, failed: 0, cancelled: 0, approval_blocked: 0 },
        unresolved_execution_leases: { count: 0, oldest_age_seconds: null },
        pending_outbox: { count: 0, oldest_age_seconds: null },
      },
      isLoading: false,
    });
    render(<OperatingMetricsPanel />);
    expect((document.body.textContent?.match(/unknown/g) ?? []).length).toBeGreaterThanOrEqual(5);
    expect(screen.getByText(/queueSample.*"size":8.*"cap":1000/)).toBeInTheDocument();
    const goalAcceptance = within(screen.getByText("goalAcceptance").parentElement!);
    expect(goalAcceptance.getByText("unknown", { exact: true })).toBeInTheDocument();
    expect(goalAcceptance.getByText('attemptedWork {"accepted":"0","attempted":"0"}')).toBeInTheDocument();
    expect(goalAcceptance.getByText('failedAndRejected {"failed":"0","rejected":"0"}')).toBeInTheDocument();
    expect(goalAcceptance.getByText('cancelledAndBlocked {"cancelled":"0","blocked":"0"}')).toBeInTheDocument();
  });

  it("omits the acceptance rate on legacy responses without work item metrics", () => {
    render(<OperatingMetricsPanel />);
    expect(screen.queryByText("goalAcceptance")).not.toBeInTheDocument();
    expect(screen.getByText("acceptedOutcomes")).toBeInTheDocument();
  });

  it("reports unknown charges when the legacy response omits charge fields", () => {
    metricsHook.mockReturnValue({ data: { ...metrics, costs: legacyCosts }, isLoading: false });
    render(<OperatingMetricsPanel />);
    expect(screen.getByText(/allAttemptCost.*"cost":"\$0\.12"/)).toBeInTheDocument();
    expect(screen.getByText(/estimatedCharges.*"amount":"unknown"/)).toHaveTextContent(/"count":"unknown"/);
  });

  it.each([
    ["zero", 0, 0, "$0.00"],
    ["zero with an estimated charge", 0, 1, "$0.00"],
    ["sub-cent", 0.001234, 1, "$0.001234"],
    ["below one microdollar", 0.00000025, 1, "<$0.000001"],
  ] as const)("formats %s costs", (_label, amount, count, formatted) => {
    metricsHook.mockReturnValue({
      data: {
        ...metrics,
        costs: { ...costs, full_cost_usd_total: amount, charged_ceiling_usd_total: amount, charged_ceiling_charge_count: count },
      },
      isLoading: false,
    });
    render(<OperatingMetricsPanel />);
    expect(screen.getByText(/allAttemptCost/)).toHaveTextContent(`"cost":"${formatted}"`);
    const estimatedCharges = screen.getByText(/estimatedCharges/);
    expect(estimatedCharges).toHaveTextContent(`"amount":"${formatted}"`);
    expect(estimatedCharges).toHaveTextContent(new RegExp(`"count":"?${count}"?[,}]`));
  });

  const chargeAmounts = [
    ["omitted", {}, "unknown"],
    ["null", { charged_ceiling_usd_total: null }, "unknown"],
    ["zero", { charged_ceiling_usd_total: 0 }, "$0.00"],
    ["below one microdollar", { charged_ceiling_usd_total: 0.00000099 }, "<$0.000001"],
    ["one microdollar", { charged_ceiling_usd_total: 0.000001 }, "$0.000001"],
    ["below the rounding midpoint", { charged_ceiling_usd_total: 0.12345649 }, "$0.123456"],
    ["at the rounding midpoint", { charged_ceiling_usd_total: 0.1234565 }, "$0.123457"],
    ["rounds to the next dollar", { charged_ceiling_usd_total: 0.9999995 }, "$1.00"],
  ] as const;
  const chargeCounts = [
    ["omitted", {}, "unknown"],
    ["null", { charged_ceiling_charge_count: null }, "unknown"],
    ["zero", { charged_ceiling_charge_count: 0 }, "0"],
    ["positive", { charged_ceiling_charge_count: 2 }, "2"],
  ] as const;

  it.each(chargeAmounts.flatMap(([amountState, amount, displayedAmount]) =>
    chargeCounts.map(([countState, count, displayedCount]) => ({
      amountState, countState, amount, count, displayedAmount, displayedCount,
    })),
  ))("shows charges independently for amount $amountState and count $countState (#639)", ({
    amount, count, displayedAmount, displayedCount,
  }) => {
    const response: ControlPlaneOperatingMetrics = {
      ...metrics,
      costs: {
        ...legacyCosts,
        full_cost_usd_total: 4,
        full_cost_usd_per_accepted_outcome: 1,
        deduplicated_budget_usage_usd_total: 4,
        ...amount,
        ...count,
      },
    };
    metricsHook.mockReturnValue({ data: response, isLoading: false });

    render(<OperatingMetricsPanel />);

    expect(screen.getByText('allAttemptCost {"cost":"$4.00"}')).toBeInTheDocument();
    expect(screen.getByText(`estimatedCharges {"amount":"${displayedAmount}","count":"${displayedCount}"}`))
      .toBeInTheDocument();
  });
});
