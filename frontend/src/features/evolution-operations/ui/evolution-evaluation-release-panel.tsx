"use client";

import { useEffect, useId, useState } from "react";
import { useTranslations } from "next-intl";

import { getControlPlaneEvolutionProposal } from "@/entities/control-plane";
import { ApiClientError } from "@/lib/api/client";
import { Button } from "@/shared/ui/button";
import { Input } from "@/shared/ui/input";
import { Label } from "@/shared/ui/label";
import { Textarea } from "@/shared/ui/textarea";

import {
  createEvolutionEvaluation,
  listEvolutionEvaluations,
  reconcileEvolutionRelease,
  recoverEvolutionRelease,
  requestEvolutionRelease,
  type EvaluationReport,
  type EvolutionReleasePayload,
} from "../api/evolution-operations";

type Proposal = { proposal_id: string; company_id: string; metadata: Record<string, unknown> };
type EvaluationInput = { baseline: Record<string, unknown>; candidate: Record<string, unknown>; policy: Record<string, unknown> };
const blankEvaluation = "";
const RELEASE_ACTIONS: EvolutionReleasePayload["action"][] = ["shadow", "canary", "promote", "rollback"];
const RELEASE_STATES = { shadow: "shadow", canary: "canary", promote: "active", rollback: "rolled_back" } as const;
const RELEASE_FIELDS = ["skill_id", "agent_id", "baseline_version", "candidate_version", "baseline_config_hash", "candidate_config_hash"] as const;

function validateEvaluation(value: unknown): value is EvaluationInput {
  if (!value || typeof value !== "object") return false;
  const data = value as Record<string, unknown>;
  for (const name of ["baseline", "candidate"]) {
    const batch = data[name];
    if (!batch || typeof batch !== "object") return false;
    const row = batch as Record<string, unknown>;
    if (typeof row.evaluation_id !== "string" || typeof row.dataset_revision !== "string" ||
      typeof row.config_revision !== "string" || !/^.+@[1-9][0-9]*$/.test(row.config_revision) || typeof row.budget_usd !== "number" ||
      !Array.isArray(row.cases) || !Array.isArray(row.results)) return false;
    const caseIds = new Set<string>();
    for (const item of row.cases) {
      if (!item || typeof item !== "object") return false;
      const testCase = item as Record<string, unknown>;
      if (typeof testCase.case_id !== "string" || typeof testCase.case_revision !== "string" ||
        (testCase.expects_policy_denial !== undefined && typeof testCase.expects_policy_denial !== "boolean") || caseIds.has(testCase.case_id)) return false;
      caseIds.add(testCase.case_id);
    }
    const resultIds = new Set<string>();
    const resultCases = new Set<string>();
    for (const item of row.results) {
      if (!item || typeof item !== "object") return false;
      const result = item as Record<string, unknown>;
      if (typeof result.result_id !== "string" || typeof result.case_id !== "string" ||
        typeof result.config_revision !== "string" || typeof result.accepted !== "boolean" ||
        typeof result.quality !== "number" || typeof result.total_attempt_cost_usd !== "number" ||
        typeof result.latency_ms !== "number" || typeof result.human_interventions !== "number" ||
        (result.policy_denied !== undefined && typeof result.policy_denied !== "boolean") ||
        (result.policy_violation !== undefined && typeof result.policy_violation !== "boolean") ||
        (result.accepted && result.policy_denied === true) ||
        resultIds.has(result.result_id) || resultCases.has(result.case_id) || !caseIds.has(result.case_id) ||
        result.config_revision !== row.config_revision) return false;
      resultIds.add(result.result_id);
      resultCases.add(result.case_id);
    }
  }
  const policy = data.policy;
  return Boolean(policy && typeof policy === "object" && typeof (policy as Record<string, unknown>).maximum_cost_per_accepted_outcome_usd === "number");
}

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" ? value as Record<string, unknown> : {};
}

function readId(value: unknown) {
  return typeof value === "string" && value.trim() ? value : undefined;
}

function releaseReceipt(value: unknown) {
  const { deployment_id, state, version, experiment_id } = record(value);
  const deploymentId = readId(deployment_id);
  if (!deploymentId || typeof version !== "number" || !Number.isSafeInteger(version) || version < 1 ||
    (state !== "shadow" && state !== "canary" && state !== "active" && state !== "rolled_back")) return;
  if (experiment_id !== null && experiment_id !== deploymentId) return;
  if ((state === "shadow" && experiment_id !== null) ||
    ((state === "canary" || state === "active") && experiment_id === null)) return;
  return { deploymentId, state, experimentId: experiment_id };
}

function requiresReleaseReview(cause: unknown) {
  if (cause instanceof TypeError) return true;
  if (!(cause instanceof ApiClientError)) return false;
  const { status, detail } = cause;
  return status === 408 || (status >= 500 && status < 600) || (status >= 200 && status < 300) ||
    (status === 403 && detail === "skill_release_approval_revoked") ||
    (status === 409 && [
      "release_command_expired_recovery_required",
      "evolution_release_owner_lost",
      "release_not_applied_pending_review",
      "release_command_not_expired",
    ].includes(detail));
}

function releaseDraft(metadata: Record<string, unknown>) {
  return {
    skill_id: typeof metadata.skill_id === "string" ? metadata.skill_id : "",
    agent_id: typeof metadata.agent_id === "string" ? metadata.agent_id : "",
    baseline_version: typeof metadata.baseline_version === "number" ? String(metadata.baseline_version) : "",
    candidate_version: typeof metadata.candidate_version === "number" ? String(metadata.candidate_version) : "",
    baseline_config_hash: typeof metadata.baseline_config_hash === "string" ? metadata.baseline_config_hash : "",
    candidate_config_hash: typeof metadata.candidate_config_hash === "string" ? metadata.candidate_config_hash : "",
  };
}

function releaseInputs(draft: ReturnType<typeof releaseDraft>) {
  const inputs = {
    skill_id: draft.skill_id.trim(), agent_id: draft.agent_id.trim(),
    baseline_version: Number(draft.baseline_version), candidate_version: Number(draft.candidate_version),
    baseline_config_hash: draft.baseline_config_hash.trim(), candidate_config_hash: draft.candidate_config_hash.trim(),
  };
  if (!inputs.skill_id || !inputs.agent_id || !Number.isInteger(inputs.baseline_version) || inputs.baseline_version < 1 ||
    !Number.isInteger(inputs.candidate_version) || inputs.candidate_version < 1 ||
    !/^[a-f0-9]{64}$/.test(inputs.baseline_config_hash) || !/^[a-f0-9]{64}$/.test(inputs.candidate_config_hash)) return;
  return inputs;
}

export function EvolutionEvaluationReleasePanel({ proposal }: { proposal: Proposal }) {
  return <ScopedEvaluationReleasePanel key={JSON.stringify([proposal.company_id, proposal.proposal_id])} proposal={proposal} />;
}

function ScopedEvaluationReleasePanel({ proposal }: { proposal: Proposal }) {
  const t = useTranslations("evolutionOperations");
  const reportSelectId = useId();
  const [json, setJson] = useState(blankEvaluation);
  const [listedReports, setListedReports] = useState<EvaluationReport[]>();
  const [createdReports, setCreatedReports] = useState<EvaluationReport[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [pendingRelease, setPendingRelease] = useState<{ payload?: EvolutionReleasePayload; deploymentId?: string }>();
  const [releaseRefreshFailed, setReleaseRefreshFailed] = useState(false);
  const { company_id: companyId, proposal_id: proposalId, metadata } = proposal;
  const [releaseState, setReleaseState] = useState<{
    draft: ReturnType<typeof releaseDraft>;
    selectedReportId?: string;
    binding?: { deploymentId: string; reportId: string };
  }>(() => ({ draft: releaseDraft(metadata) }));

  useEffect(() => {
    let active = true;
    void listEvolutionEvaluations(proposalId, companyId).then((result) => {
      if (active) {
        setListedReports(result.evaluations.filter((report) => report.company_id === companyId && report.proposal_id === proposalId));
      }
    }).catch((cause) => {
      if (active) setError(cause instanceof Error ? cause.message : String(cause));
    });
    return () => { active = false; };
  }, [companyId, proposalId]);

  const reports = [
    ...createdReports.filter((created) => !listedReports?.some((listed) => listed.evaluation_report_id === created.evaluation_report_id)),
    ...(listedReports ?? []),
  ];
  const { binding, draft, selectedReportId } = releaseState;
  const knownDeploymentId = binding?.deploymentId ?? readId(metadata.deployment_id);
  const frozenReportId = binding?.reportId ?? readId(metadata.evaluation_report_id);
  const pendingPayload = pendingRelease?.payload;
  const releaseBlocked = Boolean(pendingRelease) || releaseRefreshFailed;
  const initialDraft = releaseDraft(metadata);
  const initialInputs = releaseInputs(initialDraft);
  const initiallyFrozen = Boolean(knownDeploymentId && frozenReportId && initialInputs &&
    RELEASE_FIELDS.every((key) => initialInputs[key] === metadata[key]));
  const release = pendingPayload ? releaseDraft({ ...pendingPayload }) : initiallyFrozen && !binding ? initialDraft : draft;
  const releaseReadOnly = busy || Boolean(pendingPayload || binding) || initiallyFrozen;
  const knownDraft = binding ? draft : knownDeploymentId || frozenReportId ? initialDraft : undefined;
  const selection = pendingPayload?.evaluation_report_id ?? selectedReportId ?? frozenReportId ?? reports[0]?.evaluation_report_id;
  const selected = reports.find((report) => report.evaluation_report_id === selection);
  const releaseReport = !frozenReportId || selected?.evaluation_report_id === frozenReportId ? selected : undefined;
  const missingFrozenReport = listedReports !== undefined && !reports.some((report) => report.evaluation_report_id === frozenReportId);
  const liveReady = Boolean(selected && Number(record(selected.comparison_report.baseline).sample_count) >= 50 &&
    Number(record(selected.comparison_report.candidate).sample_count) >= 50);

  async function evaluate() {
    setBusy(true); setError("");
    if (!releaseRefreshFailed) setMessage("");
    try {
      const parsed: unknown = JSON.parse(json);
      if (!validateEvaluation(parsed)) throw new Error(t("invalidBatch"));
      const { baseline, candidate, policy } = parsed;
      const created = await createEvolutionEvaluation(proposalId, {
        company_id: companyId, baseline, candidate, policy, actor_id: "human:operator",
      });
      if (created.company_id === companyId && created.proposal_id === proposalId) {
        setCreatedReports((current) => [created, ...current.filter((report) => report.evaluation_report_id !== created.evaluation_report_id)]);
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally { setBusy(false); }
  }

  async function releaseAction(action: EvolutionReleasePayload["action"]) {
    if (busy || releaseBlocked || !releaseReport) return;
    setBusy(true); setError(""); setMessage("");
    let submitted: EvolutionReleasePayload | undefined;
    try {
      const inputs = releaseInputs(release);
      if (!inputs) throw new Error(t("invalidRelease"));
      const payload: EvolutionReleasePayload = {
        company_id: companyId,
        evaluation_report_id: releaseReport.evaluation_report_id,
        ...inputs,
        action,
      };
      if (releaseReport.baseline_skill_version_id !== `${payload.skill_id}@${payload.baseline_version}` ||
        releaseReport.candidate_skill_version_id !== `${payload.skill_id}@${payload.candidate_version}`) {
        throw new Error(t("configRevisionMismatch"));
      }
      if ((action === "canary" || action === "promote") && !liveReady) throw new Error(t("liveSampleGate"));
      submitted = payload;
      const response = await requestEvolutionRelease(proposalId, payload);
      const receipt = releaseReceipt(response);
      if (!receipt || receipt.state !== RELEASE_STATES[action] ||
        (knownDeploymentId && receipt.deploymentId !== knownDeploymentId)) {
        setPendingRelease({ payload, deploymentId: knownDeploymentId });
        setReleaseRefreshFailed(true);
        return;
      }
      setReleaseState({
        draft: releaseDraft(inputs), selectedReportId: payload.evaluation_report_id,
        binding: { deploymentId: receipt.deploymentId, reportId: payload.evaluation_report_id },
      });
      setMessage(`${t("receiverAcknowledged")} ${JSON.stringify(response)}`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      if (submitted && requiresReleaseReview(cause)) {
        setPendingRelease({ payload: submitted, deploymentId: knownDeploymentId });
      }
    } finally { setBusy(false); }
  }

  async function resolveRelease(recover: boolean) {
    if (busy) return;
    setBusy(true); setError("");
    if (!releaseRefreshFailed) setMessage("");
    let acknowledged = false;
    try {
      const submit = recover ? recoverEvolutionRelease : reconcileEvolutionRelease;
      const response = await submit(proposalId, companyId);
      acknowledged = true;
      const receipt = releaseReceipt(response);
      if (!receipt ||
        (pendingPayload && receipt.state !== RELEASE_STATES[pendingPayload.action]) ||
        (knownDeploymentId && receipt.deploymentId !== knownDeploymentId) ||
        (pendingRelease?.deploymentId && receipt.deploymentId !== pendingRelease.deploymentId)) {
        throw new Error(t("releaseRefreshFailed"));
      }
      setMessage(`${t(recover ? "recoveryCompleted" : "reconcileCompleted")} ${JSON.stringify(response)}`);

      const detail = await getControlPlaneEvolutionProposal(proposalId, companyId);
      const refreshedMetadata = record(detail.metadata);
      const { deploymentId, state, experimentId } = receipt;
      const reportId = readId(refreshedMetadata.evaluation_report_id);
      const refreshedDraft = releaseDraft(refreshedMetadata);
      const inputs = releaseInputs(refreshedDraft);
      if (detail.company_id !== companyId || detail.proposal_id !== proposalId ||
        deploymentId !== refreshedMetadata.deployment_id || state !== detail.rollout_state ||
        experimentId !== refreshedMetadata.experiment_id || !reportId ||
        (frozenReportId && reportId !== frozenReportId) ||
        (pendingPayload && reportId !== pendingPayload.evaluation_report_id) || !inputs ||
        RELEASE_FIELDS.some((key) => inputs[key] !== refreshedMetadata[key] ||
          (pendingPayload && inputs[key] !== pendingPayload[key]) ||
          (knownDraft?.[key] && knownDraft[key] !== refreshedDraft[key]))) {
        throw new Error(t("releaseRefreshFailed"));
      }
      setReleaseState({ draft: refreshedDraft, selectedReportId: reportId, binding: { deploymentId, reportId } });
      setPendingRelease(undefined);
      setReleaseRefreshFailed(false);
    } catch (cause) {
      if (acknowledged) setReleaseRefreshFailed(true);
      else if (pendingRelease && cause instanceof ApiClientError && cause.status === 404 &&
        cause.detail === "pending_release_not_found") {
        setError(t("pendingReleaseNotFound"));
      } else {
        if (recover && cause instanceof ApiClientError && cause.status === 403 &&
          (cause.detail === "skill_release_approval_required" || cause.detail === "evaluation_release_gates_failed")) {
          // Recovery commits the restored release state before either denial.
          setPendingRelease(undefined);
        } else if (requiresReleaseReview(cause)) {
          setPendingRelease((current) => current ?? {});
        }
        setError(cause instanceof Error ? cause.message : String(cause));
      }
    } finally { setBusy(false); }
  }

  return (
    <section className="mt-3 space-y-3 rounded-lg border p-3" aria-label={t("title")}>
      <h3 className="text-sm font-semibold">{t("title")}</h3>
      <p className="text-xs text-muted-foreground">{t("fixedCaseDisclaimer")}</p>
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      {releaseRefreshFailed && <p role="alert" className="text-sm text-destructive">{t("releaseRefreshFailed")}</p>}
      {message && <p role="status" className="break-all text-sm">{message}</p>}
      <label className="block space-y-1 text-xs font-medium">
        <span>{t("batchJson")}</span>
        <Textarea className="min-h-48 font-mono text-xs" value={json} onChange={(event) => setJson(event.target.value)} placeholder={t("batchPlaceholder")} />
      </label>
      <Button size="sm" disabled={busy || !json.trim()} onClick={() => void evaluate()}>{t("evaluate")}</Button>
      <div className="space-y-2">
        <Label htmlFor={reportSelectId}>{t("evaluationReport")}</Label>
        <select id={reportSelectId} className="w-full rounded-md border bg-background px-2 py-1.5 text-sm focus-visible:outline-ring"
          value={selected?.evaluation_report_id ?? ""} disabled={busy || Boolean(pendingPayload) || !reports.length}
          onChange={(event) => {
            const selectedReportId = event.target.value;
            setReleaseState((current) => ({ ...current, selectedReportId }));
          }}>
          <option value="" disabled>{t("selectEvaluationReport")}</option>
          {reports.map((report) => (
            <option key={report.evaluation_report_id} value={report.evaluation_report_id}>
              {`${report.evaluation_report_id} (${report.baseline_skill_version_id} → ${report.candidate_skill_version_id})`}
            </option>
          ))}
        </select>
      </div>
      {frozenReportId && missingFrozenReport && (
        <p role="alert" className="break-all text-sm text-destructive">{t("missingEvaluationReport", { reportId: frozenReportId })}</p>
      )}
      {frozenReportId && !missingFrozenReport && selected && !releaseReport && (
        <p className="break-all text-xs text-muted-foreground">{t("releaseRequiresEvaluationReport", { reportId: frozenReportId })}</p>
      )}
      {selected && <div className="space-y-2 rounded-md bg-muted/40 p-3">
        <p className="text-xs font-medium">
          {t("evaluationReport")}
          <code className="block break-all select-text">{selected.evaluation_report_id}</code>
        </p>
        <p className="text-xs text-muted-foreground">
          {t("baseline_version")}: <code className="break-all">{selected.baseline_skill_version_id}</code>
        </p>
        <p className="text-xs text-muted-foreground">
          {t("candidate_version")}: <code className="break-all">{selected.candidate_skill_version_id}</code>
        </p>
        <p className="text-xs font-medium">{t("reportKind")}: {String(selected.comparison_report.report_kind ?? "fixed_evaluation_case_comparison")}</p>
        <p className="text-xs text-muted-foreground">{t("liveSampleStatus")}: {liveReady ? t("liveSampleReady") : t("liveSampleInsufficient")}</p>
        <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-words text-xs">{JSON.stringify(selected.comparison_report, null, 2)}</pre>
      </div>}
      <div className="grid gap-2 sm:grid-cols-2">
        {RELEASE_FIELDS.map((key) => (
          <Input key={key} aria-label={t(key)} placeholder={t(key)} value={release[key]} readOnly={releaseReadOnly}
            onChange={(event) => {
              if (!releaseReadOnly) {
                const value = event.target.value;
                setReleaseState((current) => ({ ...current, draft: { ...current.draft, [key]: value } }));
              }
            }} />
        ))}
      </div>
      <div className="flex flex-wrap gap-2">
        {RELEASE_ACTIONS.map((action) => <Button key={action} size="sm" variant={action === "promote" ? "default" : "outline"}
          disabled={busy || releaseBlocked || !releaseReport || !release.skill_id.trim() || !release.agent_id.trim() ||
            ((action === "canary" || action === "promote") && !liveReady)} onClick={() => void releaseAction(action)}>
          {t(action)}
        </Button>)}
      </div>
      <p className="text-xs text-muted-foreground">{t("releaseApprovalNote")}</p>
      <div className={`flex flex-wrap items-center gap-2 rounded-md border p-3 ${pendingRelease ? "border-amber-400/60 bg-amber-50/50 dark:bg-amber-950/20" : ""}`}>
        <div className="min-w-0 flex-1 space-y-1 text-xs text-muted-foreground">
          <p>{t(pendingRelease ? "releasePending" : "reconcileNote")}</p>
          <p>{t("recoveryNote")}</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="outline" disabled={busy} onClick={() => void resolveRelease(false)}>{t("reconcileRelease")}</Button>
          <Button size="sm" variant="outline" disabled={busy} onClick={() => void resolveRelease(true)}>{t("recoverRelease")}</Button>
        </div>
      </div>
    </section>
  );
}
