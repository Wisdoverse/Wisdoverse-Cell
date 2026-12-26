import type { ControlPlaneAgentRun, ControlPlaneArtifact, ControlPlaneWorkItem } from "./types";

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

function readSyntheticOperatingReport(value: unknown) {
  const report = readRecord(value);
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

export function inspectArtifactOutcome(
  artifact: ControlPlaneArtifact,
  work: ControlPlaneWorkItem | undefined,
  run: ControlPlaneAgentRun | undefined,
  latestRunId: string | undefined,
): { report?: SyntheticOperatingReport; review?: "both" | "reject" } {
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

  const report = evidence && artifact.artifact_type === "run_walkthrough" &&
    artifact.created_by_agent_id === run.agent_id && artifact.goal_id === run.goal_id &&
    (payload?.status === undefined || payload.status === "succeeded")
    ? readSyntheticOperatingReport(output.response)
    : undefined;
  if (run.run_id !== latestRunId || work.status === "completed" || work.status === "cancelled") return { report };

  const boundRunId = work.metadata.native_delivery_run_id;
  if (boundRunId && (
    run.run_id !== boundRunId || run.agent_id !== "pjm-agent" || run.goal_id !== work.goal_id ||
    artifact.goal_id !== work.goal_id || artifact.artifact_type !== "run_walkthrough" ||
    artifact.created_by_agent_id !== "pjm-agent" ||
    run.metadata.native_delivery_evidence_artifact_id !== artifact.artifact_id ||
    output.status !== "delivered" || evidence?.trigger !== "native_parent_delivery" ||
    !hasText(evidence.input_payload_hash) || !hasText(evidence.output_payload_hash)
  )) return { report };

  const response = readRecord(output.response);
  const normalized = output.status === "ok" && (output.adapter === "http" || output.adapter === "process") &&
    ("cost_is_estimate" in output || "artifact_references" in output);
  const hasExecutorEvidence = hasText(output.summary) || (response && Object.keys(response).length > 0) ||
    (Array.isArray(output.artifact_references) && output.artifact_references.some(hasText));

  return { report, review: normalized && !hasExecutorEvidence ? "reject" : "both" };
}
