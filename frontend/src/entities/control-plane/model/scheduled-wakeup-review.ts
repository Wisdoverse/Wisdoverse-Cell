import type { ControlPlaneApproval } from "./types";

export interface ScheduledWakeupReview {
  approvalId: string | null;
  companyId: string | null;
  agentId: string | null;
  evidence: {
    scheduledAt: string;
    intervalSeconds: number;
    costCeilingUsd: string;
    expiresAt: string;
    intentHash: string;
  } | null;
}

function readIdentifier(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}

const utcTimestamp = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(Z|\+00:00)?$/;

function readUtcTimestamp(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const match = utcTimestamp.exec(value);
  if (!match) return null;

  // SQLite can return the UTC expiry without an offset.
  const timestamp = match[1] ? value : `${value}Z`;
  const date = new Date(timestamp);
  if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 19) !== value.slice(0, 19)) {
    return null;
  }
  return timestamp;
}

export function readScheduledWakeupReview(
  approval: ControlPlaneApproval,
): ScheduledWakeupReview | undefined {
  const { metadata } = approval;
  const isScheduled = metadata.execution_namespace === "scheduled_heartbeat";
  const isHttp = metadata.reviewed_adapter_type === "http";
  const isWakeup = metadata.reviewed_action === "wakeup";
  const isUnreviewedCustomAction =
    metadata.heartbeat_custom_action === true && !Object.hasOwn(metadata, "reviewed_action");
  if (
    !Object.hasOwn(metadata, "heartbeat_review_version") &&
    !(isScheduled && (isWakeup || (isHttp && !isUnreviewedCustomAction)))
  ) {
    return undefined;
  }

  const approvalId = readIdentifier(approval.approval_id);
  const companyId = readIdentifier(approval.company_id);
  const agentId = readIdentifier(approval.source_agent_id);
  const review = { approvalId, companyId, agentId, evidence: null };
  const parameters = metadata.reviewed_parameters;
  const intentHash = metadata.execution_intent_hash;
  const costCeilingUsd = metadata.cost_ceiling_usd;
  const expiresAt = readUtcTimestamp(approval.expires_at);
  if (
    !isScheduled ||
    metadata.heartbeat_review_version !== 1 ||
    Object.hasOwn(metadata, "heartbeat_custom_action") ||
    !isHttp ||
    !isWakeup ||
    approval.category !== "technical" ||
    approval.status !== "pending" ||
    !approvalId ||
    !companyId ||
    !agentId ||
    !expiresAt ||
    typeof intentHash !== "string" ||
    !/^[0-9a-f]{64}$/.test(intentHash) ||
    typeof costCeilingUsd !== "string" ||
    !/^(?:(?:0|[1-9]\d{0,5})\.\d{6}|1000000\.000000)$/.test(costCeilingUsd) ||
    typeof parameters !== "object" ||
    parameters === null ||
    Object.keys(parameters).length !== 3
  ) {
    return review;
  }

  const { trigger, scheduled_at, heartbeat_interval_seconds } = parameters as Record<string, unknown>;
  const scheduledAt = readUtcTimestamp(scheduled_at);
  if (
    trigger !== "heartbeat" ||
    !scheduledAt ||
    !scheduledAt.endsWith("+00:00") ||
    scheduledAt.includes(".") ||
    typeof heartbeat_interval_seconds !== "number" ||
    !Number.isSafeInteger(heartbeat_interval_seconds) ||
    heartbeat_interval_seconds < 60
  ) {
    return review;
  }

  const slot = Date.parse(scheduledAt) / 1000;
  if (
    slot % heartbeat_interval_seconds !== 0 ||
    metadata.execution_key !== `heartbeat:${agentId}:${heartbeat_interval_seconds}:${slot}` ||
    Date.parse(expiresAt) / 1000 <= slot
  ) {
    return review;
  }

  return {
    ...review,
    evidence: {
      scheduledAt,
      intervalSeconds: heartbeat_interval_seconds,
      costCeilingUsd,
      expiresAt,
      intentHash,
    },
  };
}
