import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { ControlPlaneEvolutionProposal } from "@/entities/control-plane";
import { ApiClientError } from "@/lib/api/client";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string, values?: Record<string, unknown>) =>
    [key, ...Object.values(values ?? {})].join(" "),
}));

const api = vi.hoisted(() => ({
  createEvolutionEvaluation: vi.fn(), listEvolutionEvaluations: vi.fn(), requestEvolutionRelease: vi.fn(), reconcileEvolutionRelease: vi.fn(), recoverEvolutionRelease: vi.fn(),
}));
const getProposal = vi.hoisted(() => vi.fn<(proposalId: string, companyId: string) => Promise<ControlPlaneEvolutionProposal>>());
vi.mock("../api/evolution-operations", () => api);
vi.mock("@/entities/control-plane", () => ({ getControlPlaneEvolutionProposal: getProposal }));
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
const shadowReceipt = { deployment_id: "dep-1", state: "shadow", version: 1, experiment_id: null };
const rollbackReceipt = { ...shadowReceipt, state: "rolled_back", version: 2 };
const releasedProposal: ControlPlaneEvolutionProposal = {
  ...proposal,
  tier: "L1",
  scope: "Skill release",
  evidence: {},
  expected_benefit: "Improve fixed-case evaluation results",
  risk: "Low",
  approval_state: "approved",
  approval_id: "approval-1",
  rollout_state: "shadow",
  metadata: {
    ...releaseMetadata,
    deployment_id: shadowReceipt.deployment_id,
    evaluation_report_id: report.evaluation_report_id,
    experiment_id: shadowReceipt.experiment_id,
    deployed_skill_version: releaseMetadata.baseline_version,
  },
  created_at: "2026-12-25T10:00:00Z",
  updated_at: "2026-12-25T10:01:00Z",
};
const sameVersionReports = {
  evaluations: [newerReport, report], total: 2, report_kind: "fixed_evaluation_case_comparison",
};
const liveProposal = {
  ...releasedProposal,
  metadata: { ...releasedProposal.metadata, evaluation_report_id: newerReport.evaluation_report_id },
};
const releaseFields = Object.keys(releaseMetadata) as (keyof typeof releaseMetadata)[];
const releaseActions = ["shadow", "canary", "promote", "rollback"];

function fillReleaseDraft() {
  for (const field of releaseFields) {
    fireEvent.change(screen.getByLabelText(field), { target: { value: String(releaseMetadata[field]) } });
  }
}

function expectReleaseDraft(values: Partial<typeof releaseMetadata> = {}) {
  for (const field of releaseFields) {
    expect(screen.getByLabelText(field)).toHaveValue(String(values[field] ?? ""));
  }
}

function expectReleaseBlocked() {
  for (const action of releaseActions) {
    const button = screen.getByRole("button", { name: action });
    expect(button).toBeDisabled();
    fireEvent.click(button);
  }
}

describe("EvolutionEvaluationReleasePanel", () => {
  beforeEach(() => {
    api.createEvolutionEvaluation.mockReset().mockResolvedValue(report);
    api.listEvolutionEvaluations.mockReset().mockResolvedValue({ evaluations: [], total: 0, report_kind: "fixed_evaluation_case_comparison" });
    api.requestEvolutionRelease.mockReset();
    api.reconcileEvolutionRelease.mockReset().mockResolvedValue(shadowReceipt);
    api.recoverEvolutionRelease.mockReset().mockResolvedValue(shadowReceipt);
    getProposal.mockReset().mockResolvedValue(releasedProposal);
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
    api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
    api.createEvolutionEvaluation.mockResolvedValue(createdReport);
    api.requestEvolutionRelease.mockResolvedValue(rollbackReceipt);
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
    for (const action of releaseActions) {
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
      .mockResolvedValueOnce(sameVersionReports)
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

  it.each([
    new ApiClientError(403, "skill_release_approval_required"),
    new ApiClientError(409, "frozen_release_configuration_changed"),
  ])("allows another release action after an ordinary denial: %s", async (cause) => {
    api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
    api.requestEvolutionRelease.mockRejectedValue(cause);
    render(<EvolutionEvaluationReleasePanel proposal={liveProposal} />);
    const canary = screen.getByRole("button", { name: "canary" });
    await waitFor(() => expect(canary).toBeEnabled());
    fireEvent.click(canary);
    expect(await screen.findByRole("alert")).toHaveTextContent(cause.message);
    expect(api.requestEvolutionRelease).toHaveBeenCalledExactlyOnceWith(proposal.proposal_id, {
      ...releaseMetadata, company_id: proposal.company_id, evaluation_report_id: newerReport.evaluation_report_id, action: "canary",
    });
    expect(screen.queryByText("releasePending")).not.toBeInTheDocument();
    expect(canary).toBeEnabled();
    expect(screen.getByLabelText("agent_id")).toHaveAttribute("readonly");
  });

  it.each([
    new ApiClientError(502, "evolution_release_pending_reconciliation"),
    new ApiClientError(408, "Request timeout"),
    new TypeError("Failed to fetch"),
    new ApiClientError(200, "Invalid JSON response"),
    new ApiClientError(409, "release_command_expired_recovery_required"),
    new ApiClientError(409, "evolution_release_owner_lost"),
  ])("holds the original request and reconciles an uncertain release: %s", async (cause) => {
    api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
    api.requestEvolutionRelease.mockRejectedValue(cause);
    getProposal.mockResolvedValueOnce(liveProposal);
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
    fillReleaseDraft();
    fireEvent.change(screen.getByLabelText("agent_id"), { target: { value: "  agent-a  " } });
    await waitFor(() => expect(screen.getByRole("button", { name: "shadow" })).toBeEnabled());

    fireEvent.click(screen.getByRole("button", { name: "shadow" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(cause.message);
    expect(screen.getByText("releasePending")).toBeVisible();
    expectReleaseBlocked();
    expectReleaseDraft(releaseMetadata);
    expect(screen.getByLabelText("agent_id")).toHaveAttribute("readonly");
    expect(screen.getByRole("combobox", { name: "evaluationReport" })).toBeDisabled();
    expect(api.reconcileEvolutionRelease).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "reconcileRelease" }));
    expect(await screen.findByRole("status")).toHaveTextContent("reconcileCompleted");
    expect(api.reconcileEvolutionRelease).toHaveBeenCalledExactlyOnceWith("proposal-1", "company-1");
    expect(api.requestEvolutionRelease).toHaveBeenCalledExactlyOnceWith("proposal-1", {
      ...releaseMetadata, company_id: "company-1", evaluation_report_id: newerReport.evaluation_report_id, action: "shadow",
    });
    expect(screen.getByRole("button", { name: "canary" })).toBeEnabled();
  });

  it.each([
    { proof: "the original binding", deploymentId: shadowReceipt.deployment_id, reportId: report.evaluation_report_id, accepted: true },
    { proof: "another report", deploymentId: shadowReceipt.deployment_id, reportId: newerReport.evaluation_report_id, accepted: false },
    { proof: "another deployment", deploymentId: "dep-2", reportId: report.evaluation_report_id, accepted: false },
  ])("keeps the shadow release binding when canary reconciliation returns $proof", async ({ deploymentId, reportId, accepted }) => {
    const selectedReport = { ...newerReport, evaluation_report_id: report.evaluation_report_id };
    const shadowPayload = {
      ...releaseMetadata, company_id: proposal.company_id, evaluation_report_id: selectedReport.evaluation_report_id, action: "shadow",
    };
    const canaryReceipt = { deployment_id: deploymentId, state: "canary", version: 2, experiment_id: deploymentId };
    const rolledBackReceipt = { ...rollbackReceipt, version: 3, experiment_id: shadowReceipt.deployment_id };
    const pendingError = "evolution_release_pending_reconciliation";
    api.listEvolutionEvaluations.mockResolvedValue({ ...sameVersionReports, evaluations: [newerReport, selectedReport] });
    api.requestEvolutionRelease
      .mockResolvedValueOnce(shadowReceipt)
      .mockRejectedValueOnce(new ApiClientError(502, pendingError))
      .mockResolvedValueOnce(rolledBackReceipt);
    api.reconcileEvolutionRelease.mockResolvedValueOnce(canaryReceipt);
    getProposal.mockResolvedValueOnce({
      ...releasedProposal, rollout_state: "canary",
      metadata: {
        ...releasedProposal.metadata, deployment_id: deploymentId, evaluation_report_id: reportId, experiment_id: deploymentId,
      },
    });
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
    fillReleaseDraft();
    const selector = screen.getByRole("combobox", { name: "evaluationReport" });
    await waitFor(() => expect(selector).toHaveValue(newerReport.evaluation_report_id));
    fireEvent.change(selector, { target: { value: selectedReport.evaluation_report_id } });
    fireEvent.click(screen.getByRole("button", { name: "shadow" }));
    const shadowStatus = await screen.findByRole("status");
    expect(shadowStatus).toHaveTextContent("receiverAcknowledged");
    expect(shadowStatus).toHaveTextContent(JSON.stringify(shadowReceipt));
    expect(api.requestEvolutionRelease).toHaveBeenCalledExactlyOnceWith(proposal.proposal_id, shadowPayload);

    fireEvent.change(selector, { target: { value: newerReport.evaluation_report_id } });
    expect(selector).toHaveValue(newerReport.evaluation_report_id);
    expect(screen.getByText(`releaseRequiresEvaluationReport ${selectedReport.evaluation_report_id}`)).toBeVisible();
    expectReleaseBlocked();
    expect(api.requestEvolutionRelease).toHaveBeenCalledOnce();

    fireEvent.change(selector, { target: { value: selectedReport.evaluation_report_id } });
    const canary = screen.getByRole("button", { name: "canary" });
    expect(canary).toBeEnabled();
    fireEvent.click(canary);
    expect(await screen.findByRole("alert")).toHaveTextContent(pendingError);
    expect(screen.getByText("releasePending")).toBeVisible();
    expect(selector).toBeDisabled();
    expect(selector).toHaveValue(selectedReport.evaluation_report_id);
    expectReleaseDraft(releaseMetadata);
    expectReleaseBlocked();
    expect(api.requestEvolutionRelease).toHaveBeenCalledTimes(2);
    expect(api.requestEvolutionRelease).toHaveBeenNthCalledWith(2, proposal.proposal_id, { ...shadowPayload, action: "canary" });
    expect(api.reconcileEvolutionRelease).not.toHaveBeenCalled();
    expect(getProposal).not.toHaveBeenCalled();

    const reconcile = screen.getByRole("button", { name: "reconcileRelease" });
    fireEvent.click(reconcile);
    await waitFor(() => expect(reconcile).toBeEnabled());
    expect(api.reconcileEvolutionRelease).toHaveBeenCalledExactlyOnceWith(proposal.proposal_id, proposal.company_id);
    expect(api.recoverEvolutionRelease).not.toHaveBeenCalled();
    expect(getProposal).toHaveBeenCalledTimes(deploymentId === shadowReceipt.deployment_id ? 1 : 0);
    expect(selector).toHaveValue(selectedReport.evaluation_report_id);
    expectReleaseDraft(releaseMetadata);
    expect(api.requestEvolutionRelease).toHaveBeenCalledTimes(2);

    if (!accepted) {
      expect(screen.getByRole("alert")).toHaveTextContent("releaseRefreshFailed");
      expect(screen.getByText("releasePending")).toBeVisible();
      expect(selector).toBeDisabled();
      expectReleaseBlocked();
      expect(api.requestEvolutionRelease).toHaveBeenCalledTimes(2);
      return;
    }

    expect(screen.getByRole("status")).toHaveTextContent("reconcileCompleted");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText("releasePending")).not.toBeInTheDocument();
    expect(selector).toBeEnabled();
    const rollback = screen.getByRole("button", { name: "rollback" });
    expect(rollback).toBeEnabled();
    fireEvent.click(rollback);
    const rollbackStatus = await screen.findByRole("status");
    expect(rollbackStatus).toHaveTextContent("receiverAcknowledged");
    expect(rollbackStatus).toHaveTextContent(JSON.stringify(rolledBackReceipt));
    expect(api.requestEvolutionRelease).toHaveBeenCalledTimes(3);
    expect(api.requestEvolutionRelease).toHaveBeenNthCalledWith(3, proposal.proposal_id, { ...shadowPayload, action: "rollback" });
  });

  it.each([
    { field: "evaluation_report_id", value: report.evaluation_report_id },
    { field: "skill_id", value: "another-skill" },
    { field: "agent_id", value: "another-agent" },
    { field: "baseline_version", value: 3 },
    { field: "candidate_version", value: 3 },
    { field: "baseline_config_hash", value: "c".repeat(64) },
    { field: "candidate_config_hash", value: "c".repeat(64) },
  ])("rejects recovery with a different $field from the original release", async ({ field, value }) => {
    api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
    api.requestEvolutionRelease.mockRejectedValue(new TypeError("Failed to fetch"));
    getProposal.mockResolvedValueOnce({
      ...liveProposal,
      metadata: { ...liveProposal.metadata, [field]: value },
    });
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
    fillReleaseDraft();
    await waitFor(() => expect(screen.getByRole("button", { name: "shadow" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "shadow" }));
    await screen.findByRole("alert");

    fireEvent.click(screen.getByRole("button", { name: "recoverRelease" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("releaseRefreshFailed");
    expectReleaseBlocked();
    expect(api.requestEvolutionRelease).toHaveBeenCalledOnce();
  });

  it("rejects a matching receipt and detail for a different action", async () => {
    api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
    api.requestEvolutionRelease.mockRejectedValue(new ApiClientError(408, "Request timeout"));
    api.reconcileEvolutionRelease.mockResolvedValueOnce({
      ...shadowReceipt, state: "canary", version: 2, experiment_id: shadowReceipt.deployment_id,
    });
    getProposal.mockResolvedValueOnce({
      ...liveProposal, rollout_state: "canary",
      metadata: { ...liveProposal.metadata, experiment_id: shadowReceipt.deployment_id },
    });
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
    fillReleaseDraft();
    await waitFor(() => expect(screen.getByRole("button", { name: "shadow" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "shadow" }));
    await screen.findByRole("alert");

    fireEvent.click(screen.getByRole("button", { name: "reconcileRelease" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("releaseRefreshFailed");
    expectReleaseBlocked();
    expect(api.requestEvolutionRelease).toHaveBeenCalledOnce();
  });

  it("keeps a receiver miss recoverable and directs a missing pending intent to reload", async () => {
    api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
    api.requestEvolutionRelease.mockRejectedValue(new ApiClientError(408, "Request timeout"));
    api.reconcileEvolutionRelease
      .mockRejectedValueOnce(new ApiClientError(409, "release_not_applied_pending_review"))
      .mockRejectedValueOnce(new ApiClientError(409, "evolution_release_owner_lost"))
      .mockRejectedValueOnce(new ApiClientError(404, "pending_release_not_found"));
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
    fillReleaseDraft();
    await waitFor(() => expect(screen.getByRole("button", { name: "shadow" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "shadow" }));
    await screen.findByRole("alert");

    const reconcile = screen.getByRole("button", { name: "reconcileRelease" });
    fireEvent.click(reconcile);
    expect(await screen.findByRole("alert")).toHaveTextContent("release_not_applied_pending_review");
    expect(screen.getByRole("button", { name: "recoverRelease" })).toBeEnabled();
    expectReleaseBlocked();

    fireEvent.click(reconcile);
    expect(await screen.findByRole("alert")).toHaveTextContent("evolution_release_owner_lost");
    expect(screen.getByLabelText("agent_id")).toHaveAttribute("readonly");
    expect(screen.getByRole("combobox", { name: "evaluationReport" })).toBeDisabled();
    expectReleaseBlocked();

    fireEvent.click(reconcile);
    expect(await screen.findByRole("alert")).toHaveTextContent("pendingReleaseNotFound");
    expectReleaseBlocked();
    expect(getProposal).not.toHaveBeenCalled();
    expect(api.recoverEvolutionRelease).not.toHaveBeenCalled();
    expect(api.requestEvolutionRelease).toHaveBeenCalledOnce();
  });

  it.each([
    { state: "active", experiment_id: shadowReceipt.deployment_id },
    { deployment_id: "dep-other", experiment_id: "dep-other" },
    { version: 0 },
    { experiment_id: undefined },
    { experiment_id: null },
    { experiment_id: "unrelated-experiment" },
  ])("rejects an invalid immediate canary receipt with %j", async (patch) => {
    api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
    api.requestEvolutionRelease.mockResolvedValue({
      ...shadowReceipt, state: "canary", version: 2, experiment_id: shadowReceipt.deployment_id, ...patch,
    });
    render(<EvolutionEvaluationReleasePanel proposal={liveProposal} />);
    const canary = screen.getByRole("button", { name: "canary" });
    await waitFor(() => expect(canary).toBeEnabled());
    fireEvent.click(canary);

    expect(await screen.findByRole("alert")).toHaveTextContent("releaseRefreshFailed");
    expectReleaseBlocked();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(api.requestEvolutionRelease).toHaveBeenCalledOnce();
  });

  it("runs recovery only after an explicit click and reports the recovery response", async () => {
    api.listEvolutionEvaluations.mockResolvedValue({ evaluations: [report], total: 1, report_kind: "fixed_evaluation_case_comparison" });
    render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
    fireEvent.click(screen.getByRole("button", { name: "recoverRelease" }));
    await waitFor(() => expect(api.recoverEvolutionRelease).toHaveBeenCalledWith("proposal-1", "company-1"));
    expect(api.requestEvolutionRelease).not.toHaveBeenCalled();
    expect(await screen.findByRole("status")).toHaveTextContent("recoveryCompleted");
  });

  describe.each([
    { button: "reconcileRelease", post: api.reconcileEvolutionRelease, status: "reconcileCompleted", nextScope: { company_id: "company-2" } },
    { button: "recoverRelease", post: api.recoverEvolutionRelease, status: "recoveryCompleted", nextScope: { proposal_id: "proposal-2" } },
  ])("after $button", ({ button, post, status, nextScope }) => {
    it("blocks release when the server reports a lost owner before a local request", async () => {
      api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
      post.mockRejectedValueOnce(new ApiClientError(409, "evolution_release_owner_lost"));
      render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
      fillReleaseDraft();
      await waitFor(() => expect(screen.getByRole("button", { name: "shadow" })).toBeEnabled());

      fireEvent.click(screen.getByRole("button", { name: button }));
      expect(await screen.findByRole("alert")).toHaveTextContent("evolution_release_owner_lost");
      expect(screen.getByText("releasePending")).toBeVisible();
      expectReleaseBlocked();
      expect(getProposal).not.toHaveBeenCalled();
      expect(api.requestEvolutionRelease).not.toHaveBeenCalled();
    });

    it("restores the first shadow release after reload for the next explicit request", async () => {
      const detail = Promise.withResolvers<ControlPlaneEvolutionProposal>();
      getProposal.mockReturnValueOnce(detail.promise);
      api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
      api.requestEvolutionRelease.mockResolvedValue(rollbackReceipt);
      render(<EvolutionEvaluationReleasePanel proposal={proposal} />);

      const selector = screen.getByRole("combobox", { name: "evaluationReport" });
      await waitFor(() => expect(selector).toHaveValue(newerReport.evaluation_report_id));
      expectReleaseDraft();
      expect(post).not.toHaveBeenCalled();
      expect(getProposal).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole("button", { name: button }));
      await waitFor(() => expect(getProposal).toHaveBeenCalledWith(proposal.proposal_id, proposal.company_id));
      expect(post).toHaveBeenCalledExactlyOnceWith(proposal.proposal_id, proposal.company_id);
      expect(post.mock.invocationCallOrder[0]).toBeLessThan(getProposal.mock.invocationCallOrder[0]);
      expect(api.requestEvolutionRelease).not.toHaveBeenCalled();

      await act(async () => detail.resolve(releasedProposal));
      expect(screen.getByRole("status")).toHaveTextContent(status);
      expect(selector).toHaveValue(report.evaluation_report_id);
      expectReleaseDraft(releaseMetadata);
      expect(api.requestEvolutionRelease).not.toHaveBeenCalled();

      fireEvent.change(selector, { target: { value: newerReport.evaluation_report_id } });
      for (const action of releaseActions) {
        expect(screen.getByRole("button", { name: action })).toBeDisabled();
      }
      fireEvent.change(selector, { target: { value: report.evaluation_report_id } });
      const rollback = screen.getByRole("button", { name: "rollback" });
      fireEvent.change(selector, { target: { value: newerReport.evaluation_report_id } });
      expect(rollback).toBeDisabled();
      fireEvent.change(selector, { target: { value: report.evaluation_report_id } });
      expect(rollback).toBeEnabled();
      fireEvent.click(rollback);
      expect(await screen.findByRole("status")).toHaveTextContent("receiverAcknowledged");
      expect(api.requestEvolutionRelease).toHaveBeenCalledExactlyOnceWith(proposal.proposal_id, {
        ...releaseMetadata,
        company_id: proposal.company_id,
        evaluation_report_id: report.evaluation_report_id,
        action: "rollback",
      });
    });

    it.each([
      { reason: "the detail request fails", detail: new Error("503 proposal detail unavailable") },
      { reason: "the proposal differs", detail: { ...releasedProposal, proposal_id: "proposal-2" } },
      { reason: "the company differs", detail: { ...releasedProposal, company_id: "company-2" } },
      {
        reason: "the deployment differs",
        detail: { ...releasedProposal, metadata: { ...releasedProposal.metadata, deployment_id: "dep-2" } },
      },
      { reason: "the rollout state differs", detail: { ...releasedProposal, rollout_state: "canary" as const } },
      {
        reason: "the report binding is missing",
        detail: { ...releasedProposal, metadata: { ...releasedProposal.metadata, evaluation_report_id: undefined } },
      },
      {
        reason: "a frozen field is missing",
        detail: { ...releasedProposal, metadata: { ...releasedProposal.metadata, candidate_config_hash: undefined } },
      },
    ])("blocks all release actions when $reason", async ({ detail }) => {
      if (detail instanceof Error) getProposal.mockRejectedValueOnce(detail);
      else getProposal.mockResolvedValueOnce(detail);
      api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
      render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
      fillReleaseDraft();
      await waitFor(() => expect(screen.getByRole("button", { name: "shadow" })).toBeEnabled());

      fireEvent.click(screen.getByRole("button", { name: button }));
      expect(await screen.findByRole("alert")).toHaveTextContent("releaseRefreshFailed");
      expect(screen.getByRole("status")).toHaveTextContent(status);
      expect(getProposal).toHaveBeenCalledExactlyOnceWith(proposal.proposal_id, proposal.company_id);
      for (const action of releaseActions) {
        const releaseButton = screen.getByRole("button", { name: action });
        expect(releaseButton).toBeDisabled();
        fireEvent.click(releaseButton);
      }
      expect(api.requestEvolutionRelease).not.toHaveBeenCalled();
    });

    it("discards detail that arrives after the scope changes", async () => {
      const detail = Promise.withResolvers<ControlPlaneEvolutionProposal>();
      getProposal.mockReturnValueOnce(detail.promise);
      const nextMetadata = { ...releaseMetadata, agent_id: "agent-next", candidate_config_hash: "c".repeat(64) };
      const nextReport = { ...report, ...nextScope, evaluation_report_id: "evr-next" };
      const nextProposal = {
        ...proposal,
        ...nextScope,
        metadata: { ...nextMetadata, deployment_id: "dep-2", evaluation_report_id: nextReport.evaluation_report_id },
      };
      api.listEvolutionEvaluations
        .mockResolvedValueOnce(sameVersionReports)
        .mockResolvedValueOnce({ ...sameVersionReports, evaluations: [nextReport], total: 1 });
      const { rerender } = render(<EvolutionEvaluationReleasePanel proposal={proposal} />);
      fireEvent.click(screen.getByRole("button", { name: button }));
      await waitFor(() => expect(getProposal).toHaveBeenCalledWith(proposal.proposal_id, proposal.company_id));

      rerender(<EvolutionEvaluationReleasePanel proposal={nextProposal} />);
      const selector = screen.getByRole("combobox", { name: "evaluationReport" });
      await waitFor(() => expect(selector).toHaveValue(nextReport.evaluation_report_id));
      await act(async () => detail.resolve(releasedProposal));

      expect(selector).toHaveValue(nextReport.evaluation_report_id);
      expectReleaseDraft(nextMetadata);
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(screen.queryByRole("status")).not.toBeInTheDocument();
      expect(api.requestEvolutionRelease).not.toHaveBeenCalled();
    });
  });

  it.each([
    {
      reason: "skill_release_approval_required",
      nextAction: "canary",
      receipt: { ...shadowReceipt, state: "canary", version: 2, experiment_id: shadowReceipt.deployment_id },
    },
    { reason: "evaluation_release_gates_failed", nextAction: "rollback", receipt: rollbackReceipt },
  ])("allows an explicit $nextAction on the restored release after recovery returns $reason", async ({ reason, nextAction, receipt }) => {
    api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
    api.requestEvolutionRelease
      .mockRejectedValueOnce(new ApiClientError(408, "Request timeout"))
      .mockResolvedValueOnce(receipt);
    api.recoverEvolutionRelease.mockRejectedValueOnce(new ApiClientError(403, reason));
    render(<EvolutionEvaluationReleasePanel proposal={liveProposal} />);
    const canary = screen.getByRole("button", { name: "canary" });
    await waitFor(() => expect(canary).toBeEnabled());
    fireEvent.click(canary);
    expect(await screen.findByRole("alert")).toHaveTextContent("Request timeout");
    expectReleaseBlocked();
    expect(api.recoverEvolutionRelease).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "recoverRelease" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(reason);
    expect(api.recoverEvolutionRelease).toHaveBeenCalledExactlyOnceWith(proposal.proposal_id, proposal.company_id);
    expect(api.requestEvolutionRelease).toHaveBeenCalledOnce();
    expect(screen.queryByText("releasePending")).not.toBeInTheDocument();
    expectReleaseDraft(releaseMetadata);
    for (const field of releaseFields) expect(screen.getByLabelText(field)).toHaveAttribute("readonly");

    const selector = screen.getByRole("combobox", { name: "evaluationReport" });
    const release = screen.getByRole("button", { name: nextAction });
    expect(selector).toHaveValue(newerReport.evaluation_report_id);
    fireEvent.change(selector, { target: { value: report.evaluation_report_id } });
    expect(release).toBeDisabled();
    fireEvent.change(selector, { target: { value: newerReport.evaluation_report_id } });
    expect(release).toBeEnabled();
    fireEvent.click(release);
    expect(await screen.findByRole("status")).toHaveTextContent("receiverAcknowledged");
    expect(api.requestEvolutionRelease).toHaveBeenNthCalledWith(2, proposal.proposal_id, {
      ...releaseMetadata, company_id: proposal.company_id, evaluation_report_id: newerReport.evaluation_report_id, action: nextAction,
    });
  });

  it.each([
    { button: "reconcileRelease", post: api.reconcileEvolutionRelease, status: 403, reason: "skill_release_approval_required" },
    { button: "recoverRelease", post: api.recoverEvolutionRelease, status: 409, reason: "evaluation_release_gates_failed" },
    { button: "recoverRelease", post: api.recoverEvolutionRelease, status: 403, reason: "evolution_release_forbidden" },
  ])("keeps the release pending when $button returns $status $reason", async ({ button, post, status, reason }) => {
    api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
    api.requestEvolutionRelease.mockRejectedValueOnce(new ApiClientError(403, "skill_release_approval_revoked"));
    post.mockRejectedValueOnce(new ApiClientError(status, reason));
    render(<EvolutionEvaluationReleasePanel proposal={liveProposal} />);
    const canary = screen.getByRole("button", { name: "canary" });
    await waitFor(() => expect(canary).toBeEnabled());
    fireEvent.click(canary);
    expect(await screen.findByRole("alert")).toHaveTextContent("skill_release_approval_revoked");
    expectReleaseBlocked();

    fireEvent.click(screen.getByRole("button", { name: button }));
    expect(await screen.findByRole("alert")).toHaveTextContent(reason);
    expect(screen.getByText("releasePending")).toBeVisible();
    expect(screen.getByRole("button", { name: "recoverRelease" })).toBeEnabled();
    expectReleaseBlocked();
    expect(api.requestEvolutionRelease).toHaveBeenCalledOnce();
  });

  it("keeps the refresh failure blocked when recovery clears the pending release", async () => {
    api.listEvolutionEvaluations.mockResolvedValue(sameVersionReports);
    api.requestEvolutionRelease.mockResolvedValueOnce(shadowReceipt);
    const reason = "skill_release_approval_required";
    api.recoverEvolutionRelease.mockRejectedValueOnce(new ApiClientError(403, reason));
    render(<EvolutionEvaluationReleasePanel proposal={liveProposal} />);
    const canary = screen.getByRole("button", { name: "canary" });
    await waitFor(() => expect(canary).toBeEnabled());
    fireEvent.click(canary);
    expect(await screen.findByRole("alert")).toHaveTextContent("releaseRefreshFailed");
    expect(screen.getByText("releasePending")).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "recoverRelease" }));
    expect(await screen.findByText(reason)).toHaveAttribute("role", "alert");
    expect(screen.queryByText("releasePending")).not.toBeInTheDocument();
    expect(screen.getByText("releaseRefreshFailed")).toHaveAttribute("role", "alert");
    expectReleaseBlocked();
    expect(api.requestEvolutionRelease).toHaveBeenCalledOnce();
  });
});
