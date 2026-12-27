import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string, values?: Record<string, unknown>) =>
    [key, ...Object.values(values ?? {})].join(" "),
}));

const api = vi.hoisted(() => ({
  createEvolutionEvaluation: vi.fn(), listEvolutionEvaluations: vi.fn(), requestEvolutionRelease: vi.fn(), reconcileEvolutionRelease: vi.fn(), recoverEvolutionRelease: vi.fn(),
}));
vi.mock("../api/evolution-operations", () => api);
import { EvolutionEvaluationReleasePanel } from "./evolution-evaluation-release-panel";

const proposal = { proposal_id: "proposal-1", company_id: "company-1", metadata: {} };
const input = {
  baseline: { evaluation_id: "base-eval", dataset_revision: "set-v1", config_revision: "skill@1", budget_usd: 2,
    cases: [{ case_id: "c1", case_revision: "1", expects_policy_denial: false }],
    results: [{ result_id: "r1", case_id: "c1", config_revision: "skill@1", accepted: true, quality: 0.9, total_attempt_cost_usd: 0.2, latency_ms: 100, human_interventions: 0 }] },
  candidate: { evaluation_id: "candidate-eval", dataset_revision: "set-v1", config_revision: "skill@2", budget_usd: 2,
    cases: [{ case_id: "c1", case_revision: "1", expects_policy_denial: false }],
    results: [{ result_id: "r2", case_id: "c1", config_revision: "skill@2", accepted: true, quality: 0.95, total_attempt_cost_usd: 0.1, latency_ms: 80, human_interventions: 0 }] },
  policy: { maximum_cost_per_accepted_outcome_usd: 1 },
};
const report = {
  evaluation_report_id: "evr-1", company_id: "company-1", proposal_id: "proposal-1",
  baseline_skill_version_id: "skill-a@1", candidate_skill_version_id: "skill-a@2",
  comparison_report: { eligible: true, report_kind: "fixed_evaluation_case_comparison", baseline: { sample_count: 1 }, candidate: { sample_count: 1 } },
};
const newerReport = {
  ...report,
  evaluation_report_id: "evr_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  comparison_report: { ...report.comparison_report, baseline: { sample_count: 50 }, candidate: { sample_count: 50 } },
};
const releaseMetadata = {
  skill_id: "skill-a", agent_id: "agent-a", baseline_version: 1, candidate_version: 2,
  baseline_config_hash: "a".repeat(64), candidate_config_hash: "b".repeat(64),
};

describe("EvolutionEvaluationReleasePanel", () => {
  beforeEach(() => {
    api.createEvolutionEvaluation.mockReset().mockResolvedValue(report);
    api.listEvolutionEvaluations.mockReset().mockResolvedValue({ evaluations: [], total: 0, report_kind: "fixed_evaluation_case_comparison" });
    api.requestEvolutionRelease.mockReset();
    api.reconcileEvolutionRelease.mockReset().mockResolvedValue({ state: "acknowledged" });
    api.recoverEvolutionRelease.mockReset().mockResolvedValue({ state: "recovered" });
  });

  it.each(["baseline", "candidate"] as const)("rejects an accepted policy denial in the %s", async (arm) => {
    const invalid = structuredClone(input);
    Object.assign(invalid[arm].results[0], { policy_denied: true });
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
    fireEvent.change(screen.getByPlaceholderText("batchPlaceholder"), { target: { value: JSON.stringify(invalid) } });
    fireEvent.click(screen.getByRole("button", { name: "evaluate" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("invalidBatch");
    expect(api.createEvolutionEvaluation).not.toHaveBeenCalled();
  });

  it("validates fixed-case JSON before recording and shows the returned report and sample gate", async () => {
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
    fireEvent.change(screen.getByPlaceholderText("batchPlaceholder"), { target: { value: "{}" } });
    fireEvent.click(screen.getByRole("button", { name: "evaluate" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("invalidBatch");
    expect(api.createEvolutionEvaluation).not.toHaveBeenCalled();
    const pastedInput = { ...input, company_id: "stale-company", actor_id: "stale-actor" };
    fireEvent.change(screen.getByPlaceholderText("batchPlaceholder"), { target: { value: JSON.stringify(pastedInput) } });
    fireEvent.click(screen.getByRole("button", { name: "evaluate" }));
    await waitFor(() => expect(api.createEvolutionEvaluation).toHaveBeenCalledWith("proposal-1", {
      company_id: "company-1", baseline: input.baseline, candidate: input.candidate, policy: input.policy, actor_id: "human:operator",
    }));
    expect((await screen.findAllByText(/fixed_evaluation_case_comparison/)).length).toBeGreaterThan(0);
    expect(screen.getByText(/liveSampleInsufficient/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "canary" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "promote" })).toBeDisabled();
  });

  it("keeps the frozen report selectable after another evaluation and rolls back only with that report", async () => {
    const frozenId = report.evaluation_report_id;
    const newerId = newerReport.evaluation_report_id;
    const createdReport = { ...newerReport, evaluation_report_id: "evr-c" };
    api.listEvolutionEvaluations.mockResolvedValue({
      evaluations: [newerReport, report], total: 2, report_kind: "fixed_evaluation_case_comparison",
    });
    api.createEvolutionEvaluation.mockResolvedValue(createdReport);
    api.requestEvolutionRelease.mockResolvedValue({ state: "rolled_back" });
    render(<EvolutionEvaluationReleasePanel proposal={{
      ...proposal,
      metadata: { ...releaseMetadata, deployment_id: "dep-1", evaluation_report_id: frozenId },
    }} />);

    const options = await screen.findAllByRole("option", { name: /evr[-_]/ });
    expect(options).toHaveLength(2);
    expect(options[0]).toHaveTextContent(newerId);
    expect(options[1]).toHaveTextContent(frozenId);
    for (const option of options) {
      expect(option).toHaveTextContent(report.baseline_skill_version_id);
      expect(option).toHaveTextContent(report.candidate_skill_version_id);
    }
    const selector = screen.getByRole("combobox", { name: "evaluationReport" });
    expect(selector).toHaveValue(frozenId);
    expect(screen.getByText(frozenId, { exact: true, selector: ":not(option)" })).toBeVisible();
    expect(screen.getByText(/liveSampleInsufficient/)).toBeInTheDocument();

    fireEvent.change(screen.getByPlaceholderText("batchPlaceholder"), { target: { value: JSON.stringify(input) } });
    fireEvent.click(screen.getByRole("button", { name: "evaluate" }));
    expect(await screen.findByRole("option", { name: /evr-c/ })).toBeInTheDocument();
    expect(within(selector).getByRole("option", { name: /evr-1/ })).toBeInTheDocument();

    fireEvent.change(selector, { target: { value: newerId } });
    expect(screen.getByText(newerId, { exact: true, selector: ":not(option)" })).toBeVisible();
    expect(screen.getByText(/"sample_count": 50/)).toBeInTheDocument();
    expect(screen.getByText(/liveSampleReady/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "canary" })).toBeDisabled();
    const rollback = screen.getByRole("button", { name: "rollback" });
    expect(rollback).toBeDisabled();
    fireEvent.click(rollback);
    expect(api.requestEvolutionRelease).not.toHaveBeenCalled();

    fireEvent.change(selector, { target: { value: frozenId } });
    expect(screen.getByText(/"sample_count": 1\b/)).toBeInTheDocument();
    expect(screen.getByText(/liveSampleInsufficient/)).toBeInTheDocument();
    expect(rollback).toBeEnabled();
    expect(api.requestEvolutionRelease).not.toHaveBeenCalled();
    fireEvent.click(rollback);
    expect(await screen.findByRole("status")).toHaveTextContent("receiverAcknowledged");
    expect(api.requestEvolutionRelease).toHaveBeenCalledOnce();
    expect(api.requestEvolutionRelease).toHaveBeenCalledWith(proposal.proposal_id, {
      ...releaseMetadata, company_id: proposal.company_id, evaluation_report_id: frozenId, action: "rollback",
    });
  });

  it("keeps a newly created report selected when the initial list resolves late", async () => {
    const pending = Promise.withResolvers<{ evaluations: typeof report[]; total: number; report_kind: string }>();
    api.listEvolutionEvaluations.mockReturnValue(pending.promise);
    api.createEvolutionEvaluation.mockResolvedValue(newerReport);
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);

    fireEvent.change(screen.getByPlaceholderText("batchPlaceholder"), { target: { value: JSON.stringify(input) } });
    fireEvent.click(screen.getByRole("button", { name: "evaluate" }));
    const selector = screen.getByRole("combobox", { name: "evaluationReport" });
    expect(await screen.findByText(newerReport.evaluation_report_id, { exact: true })).toBeVisible();
    expect(selector).toHaveValue(newerReport.evaluation_report_id);

    pending.resolve({ evaluations: [report], total: 1, report_kind: "fixed_evaluation_case_comparison" });
    await within(selector).findByRole("option", { name: /evr-1/ });
    const options = within(selector).getAllByRole("option", { name: /evr[-_]/ });
    expect(options).toHaveLength(2);
    expect(options[0]).toHaveTextContent(newerReport.evaluation_report_id);
    expect(options[1]).toHaveTextContent(report.evaluation_report_id);
    expect(selector).toHaveValue(newerReport.evaluation_report_id);
    expect(screen.getByText(/"sample_count": 50/)).toBeInTheDocument();
    expect(api.requestEvolutionRelease).not.toHaveBeenCalled();
  });

  it("warns when the frozen report is missing and blocks dispatch with a replacement", async () => {
    const missingId = "evr-missing";
    api.listEvolutionEvaluations.mockResolvedValue({
      evaluations: [newerReport], total: 1, report_kind: "fixed_evaluation_case_comparison",
    });
    render(<EvolutionEvaluationReleasePanel proposal={{
      ...proposal,
      metadata: { ...releaseMetadata, deployment_id: "dep-1", evaluation_report_id: missingId },
    }} />);

    await screen.findByRole("option", { name: new RegExp(newerReport.evaluation_report_id) });
    expect(screen.getByText(missingId, { exact: false, selector: ":not(option)" })).toBeVisible();
    const selector = screen.getByRole("combobox", { name: "evaluationReport" });
    expect(selector).not.toHaveValue(newerReport.evaluation_report_id);
    expect(screen.queryByText(/liveSampleReady/)).not.toBeInTheDocument();

    fireEvent.change(selector, { target: { value: newerReport.evaluation_report_id } });
    expect(screen.getByText(/liveSampleReady/)).toBeInTheDocument();
    for (const action of ["shadow", "canary", "promote", "rollback"]) {
      const releaseButton = screen.getByRole("button", { name: action });
      expect(releaseButton).toBeDisabled();
      fireEvent.click(releaseButton);
    }
    expect(api.requestEvolutionRelease).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "reconcileRelease" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "recoverRelease" })).toBeEnabled();
  });

  it.each([
    { company_id: "company-2", proposal_id: proposal.proposal_id },
    { company_id: proposal.company_id, proposal_id: "proposal-2" },
  ])("clears report selection when the scope changes to $company_id and $proposal_id", async (scope) => {
    const nextReport = { ...report, ...scope, evaluation_report_id: "evr-next" };
    api.listEvolutionEvaluations
      .mockResolvedValueOnce({ evaluations: [newerReport, report], total: 2, report_kind: "fixed_evaluation_case_comparison" })
      .mockResolvedValueOnce({ evaluations: [nextReport], total: 1, report_kind: "fixed_evaluation_case_comparison" });
    const { rerender } = render(<EvolutionEvaluationReleasePanel proposal={proposal} />);

    const selector = await screen.findByRole("combobox", { name: "evaluationReport" });
    await waitFor(() => expect(selector).toHaveValue(newerReport.evaluation_report_id));
    fireEvent.change(selector, { target: { value: report.evaluation_report_id } });
    expect(selector).toHaveValue(report.evaluation_report_id);

    rerender(<EvolutionEvaluationReleasePanel proposal={{ ...proposal, ...scope }} />);
    expect(screen.queryByRole("option", { name: /evr-1/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/liveSampleInsufficient/)).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "evaluationReport" })).toHaveValue(nextReport.evaluation_report_id));
    expect(api.listEvolutionEvaluations).toHaveBeenLastCalledWith(scope.proposal_id, scope.company_id);
    expect(api.requestEvolutionRelease).not.toHaveBeenCalled();
  });

  it("submits a release only after required release identifiers are supplied and surfaces approval denial", async () => {
    api.listEvolutionEvaluations.mockResolvedValue({ evaluations: [report], total: 1, report_kind: "fixed_evaluation_case_comparison" });
    api.requestEvolutionRelease.mockRejectedValue(new Error("403 skill_release_approval_required"));
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
    for (const [label, value] of [
      ["skill_id", "skill-a"], ["agent_id", "agent-a"], ["baseline_version", "1"], ["candidate_version", "2"],
      ["baseline_config_hash", "a".repeat(64)], ["candidate_config_hash", "b".repeat(64)],
    ]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
    await waitFor(() => expect(screen.getByRole("button", { name: "shadow" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "shadow" }));
    await waitFor(() => expect(api.requestEvolutionRelease).toHaveBeenCalledWith("proposal-1", {
      company_id: "company-1", evaluation_report_id: "evr-1", skill_id: "skill-a", agent_id: "agent-a",
      baseline_version: 1, candidate_version: 2, baseline_config_hash: "a".repeat(64),
      candidate_config_hash: "b".repeat(64), action: "shadow",
    }));
    expect(await screen.findByRole("alert")).toHaveTextContent("403 skill_release_approval_required");
  });

  it("offers reconciliation after an uncertain release and never resubmits the release", async () => {
    api.listEvolutionEvaluations.mockResolvedValue({ evaluations: [report], total: 1, report_kind: "fixed_evaluation_case_comparison" });
    api.requestEvolutionRelease.mockRejectedValue(new Error("502 evolution_release_pending_reconciliation"));
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
    for (const [label, value] of [
      ["skill_id", "skill-a"], ["agent_id", "agent-a"], ["baseline_version", "1"], ["candidate_version", "2"],
      ["baseline_config_hash", "a".repeat(64)], ["candidate_config_hash", "b".repeat(64)],
    ]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
    await waitFor(() => expect(screen.getByRole("button", { name: "shadow" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "shadow" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("evolution_release_pending_reconciliation");
    fireEvent.click(screen.getByRole("button", { name: "reconcileRelease" }));
    await waitFor(() => expect(api.reconcileEvolutionRelease).toHaveBeenCalledWith("proposal-1", "company-1"));
    expect(api.requestEvolutionRelease).toHaveBeenCalledOnce();
    expect(await screen.findByRole("status")).toHaveTextContent("reconcileCompleted");
    expect(screen.getByRole("button", { name: "reconcileRelease" })).toBeInTheDocument();
  });

  it("runs recovery only after an explicit click and reports the recovery response", async () => {
    api.listEvolutionEvaluations.mockResolvedValue({ evaluations: [report], total: 1, report_kind: "fixed_evaluation_case_comparison" });
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
    fireEvent.click(screen.getByRole("button", { name: "recoverRelease" }));
    await waitFor(() => expect(api.recoverEvolutionRelease).toHaveBeenCalledWith("proposal-1", "company-1"));
    expect(api.requestEvolutionRelease).not.toHaveBeenCalled();
    expect(await screen.findByRole("status")).toHaveTextContent("recoveryCompleted");
  });

  it("keeps the pending recovery controls available and shows recovery errors", async () => {
    api.recoverEvolutionRelease.mockRejectedValue(new Error("403 evolution_release_approval_required"));
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
    fireEvent.click(screen.getByRole("button", { name: "recoverRelease" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("403 evolution_release_approval_required");
    expect(screen.getByRole("button", { name: "recoverRelease" })).toBeInTheDocument();
  });
});
