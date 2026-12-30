import type { ControlPlaneAgentRun, ControlPlaneArtifact, ControlPlaneWorkItem, WorkItemStatus } from "./types";

function readRecord(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : undefined;
}

function hasText(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0;
}

function isAmount(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function isCount(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

function readSyntheticOperatingReport(report: Record<string, unknown> | undefined) {
  if (
    report?.synthetic !== true || report.metric_classification !== "synthetic_sample" ||
    report.report_type !== "operating_report" || !hasText(report.period)
  ) return;

  const metrics = readRecord(report.metrics);
  if (!metrics) return;
  const {
    recognized_revenue_usd,
    operating_expense_usd,
    net_operating_income_usd,
    open_work_items,
    at_risk_work_items,
  } = metrics;
  if (
    !isAmount(recognized_revenue_usd) || !isAmount(operating_expense_usd) || !isAmount(net_operating_income_usd) ||
    !isCount(open_work_items) || !isCount(at_risk_work_items)
  ) return;

  return {
    period: report.period,
    recognized_revenue_usd,
    operating_expense_usd,
    net_operating_income_usd,
    open_work_items,
    at_risk_work_items,
  };
}

export type SyntheticOperatingReport = NonNullable<ReturnType<typeof readSyntheticOperatingReport>>;

function matchesRunLineage(record: Record<string, unknown>, run: ControlPlaneAgentRun): boolean {
  return (["company_id", "work_item_id", "run_id", "agent_id", "goal_id"] as const)
    .every((field) => record[field] === undefined || record[field] === run[field]);
}

function readExecutorEvidence(
  output: Record<string, unknown>,
  response: Record<string, unknown> | undefined,
  hasReport: boolean,
) {
  const total = isCount(response?.total) ? response.total : undefined;
  const discrepancies = isCount(response?.discrepancies) ? response.discrepancies : undefined;
  const businessSummary = hasText(output.summary) ? output.summary : undefined;
  const summary = businessSummary && Array.from(businessSummary).length <= 20_000 ? businessSummary : undefined;
  const references = Array.isArray(output.artifact_references) ? output.artifact_references : [];
  const reportReferences = references.slice(0, 100).filter((reference): reference is string =>
    typeof reference === "string" && /^artifact:\/\/reports\/[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(reference)
  );
  const allowedResponseKeys = hasReport ? ["synthetic", "metric_classification", "report_type", "period", "metrics"] : [];
  if (total !== undefined) allowedResponseKeys.push("total");
  if (discrepancies !== undefined) allowedResponseKeys.push("discrepancies");
  const reportMetrics = hasReport ? readRecord(response?.metrics) : undefined;
  const hasAdditionalEvidence =
    businessSummary !== summary ||
    references.length !== reportReferences.length ||
    (output.artifact_references !== undefined && !Array.isArray(output.artifact_references)) ||
    (response ? Object.keys(response).some((key) => !allowedResponseKeys.includes(key))
      : output.response !== undefined) ||
    Object.keys(reportMetrics ?? {}).some((key) => ![
      "recognized_revenue_usd", "operating_expense_usd", "net_operating_income_usd", "open_work_items", "at_risk_work_items",
    ].includes(key)) ||
    Object.keys(output).some((key) => ![
      "status", "adapter", "cost_usd", "cost_is_estimate", "summary", "response", "artifact_references",
    ].includes(key));

  if (total === undefined && discrepancies === undefined && !summary && !reportReferences.length && !hasAdditionalEvidence) {
    return;
  }

  return { total, discrepancies, summary, reportReferences: [...new Set(reportReferences)], hasAdditionalEvidence };
}

export type ExecutorEvidence = NonNullable<ReturnType<typeof readExecutorEvidence>>;

export function isWorkItemClosedForOutcome(status: WorkItemStatus): boolean {
  return status === "completed" || status === "failed" || status === "cancelled";
}

export function inspectArtifactOutcome(
  artifact: ControlPlaneArtifact,
  work: ControlPlaneWorkItem | undefined,
  run: ControlPlaneAgentRun | undefined,
  latestRunId: string | undefined,
): { report?: SyntheticOperatingReport; executorEvidence?: ExecutorEvidence; review?: "both" | "reject" } {
  if (
    !work || run?.status !== "succeeded" || !hasText(artifact.content_hash) ||
    artifact.company_id !== work.company_id || run.company_id !== work.company_id ||
    artifact.work_item_id !== work.work_item_id || run.work_item_id !== work.work_item_id ||
    artifact.run_id !== run.run_id
  ) return {};

  const evidence = readRecord(artifact.metadata.evidence);
  if (
    artifact.metadata.evidence != null &&
    (!evidence || evidence.run_id !== run.run_id || evidence.status !== "succeeded")
  ) return {};

  const payload = readRecord(run.output_events.at(-1)?.payload);
  const output = readRecord(payload?.output);
  if (!output || Object.keys(output).length === 0 || output.status === "recorded") return {};

  const boundRunId = work.metadata.native_delivery_run_id;
  if (boundRunId && (
    run.run_id !== boundRunId || run.agent_id !== "pjm-agent" || run.goal_id !== work.goal_id ||
    artifact.goal_id !== work.goal_id || artifact.artifact_type !== "run_walkthrough" ||
    artifact.created_by_agent_id !== "pjm-agent" ||
    run.metadata.native_delivery_evidence_artifact_id !== artifact.artifact_id ||
    output.status !== "delivered" || evidence?.trigger !== "native_parent_delivery" ||
    !hasText(evidence.input_payload_hash) || !hasText(evidence.output_payload_hash)
  )) return {};

  const evidenceAdapter = evidence?.adapter_type;
  const runAdapter = run.metadata.adapter_type;
  const isExecutorSuccess = output.status === "ok" && (output.adapter === "http" || output.adapter === "process");
  const canPreview = isExecutorSuccess && evidence && payload &&
    artifact.artifact_type === "run_walkthrough" && artifact.created_by_agent_id === run.agent_id &&
    artifact.goal_id === run.goal_id && run.goal_id === work.goal_id &&
    (payload.status === undefined || payload.status === "succeeded") &&
    (evidenceAdapter === output.adapter || (output.adapter === "process" &&
      (evidenceAdapter === "codex_local" || evidenceAdapter === "claude_local"))) &&
    (runAdapter === undefined || runAdapter === evidenceAdapter) &&
    matchesRunLineage(evidence, run) && matchesRunLineage(payload, run);
  const response = readRecord(output.response);
  const normalized = isExecutorSuccess && ("cost_is_estimate" in output || "artifact_references" in output);
  const report = canPreview ? readSyntheticOperatingReport(response) : undefined;
  const executorEvidence = canPreview && normalized ? readExecutorEvidence(output, response, report !== undefined) : undefined;
  const preview = { report, executorEvidence };
  if (run.run_id !== latestRunId || isWorkItemClosedForOutcome(work.status)) return preview;

  const hasExecutorEvidence = hasText(output.summary) || (response && Object.keys(response).length > 0) ||
    (Array.isArray(output.artifact_references) && output.artifact_references.some(hasText));

  return { ...preview, review: normalized && !hasExecutorEvidence ? "reject" : "both" };
}
