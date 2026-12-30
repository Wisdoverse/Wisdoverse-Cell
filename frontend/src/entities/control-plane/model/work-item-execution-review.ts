import type { ControlPlaneApproval, ControlPlaneWorkItem } from "./types";
import { readUtcTimestamp } from "./utc-timestamp";

type WorkScope = Pick<ControlPlaneWorkItem, "company_id" | "work_item_id" | "owner_agent_id" | "owner_user_id"> &
  Partial<Pick<ControlPlaneWorkItem, "goal_id">>;
type Review = Pick<ControlPlaneApproval, "company_id" | "work_item_id" | "source_agent_id" | "status" | "metadata" | "created_at"> &
  Partial<Pick<ControlPlaneApproval, "approval_id" | "goal_id">>;

export type ApprovedWork = { goalId: string; workItemId: string; approvalId: string };

function isApprovedWorkId(value: unknown): value is string {
  return typeof value === "string" && /^[a-zA-Z0-9_-]{1,48}$/.test(value);
}

export function readApprovedWork(goalId: unknown, workItemId: unknown, approvalId: unknown): ApprovedWork | undefined {
  if (isApprovedWorkId(goalId) && isApprovedWorkId(workItemId) && isApprovedWorkId(approvalId)) {
    return { goalId, workItemId, approvalId };
  }
}

function readRecord(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : undefined;
}

const withheldValue = /\[(?:REDACTED(?:_URL)?|TRUNCATED|UNSUPPORTED_VALUE)\]/;

function matchesIdentifier(value: unknown, expected: string | null): boolean {
  return value === expected && (expected === null || !withheldValue.test(expected));
}

function matchesOwnerAndExecutor({ metadata, source_agent_id }: Review, item: WorkScope): boolean {
  if (!item.owner_agent_id || !matchesIdentifier(source_agent_id, item.owner_agent_id)) return false;

  if (Object.hasOwn(metadata, "execution_work_owner")) {
    const owner = readRecord(metadata.execution_work_owner);
    return !!owner && Object.hasOwn(owner, "owner_agent_id") && Object.hasOwn(owner, "owner_user_id") &&
      matchesIdentifier(owner.owner_agent_id, item.owner_agent_id) &&
      matchesIdentifier(owner.owner_user_id, item.owner_user_id);
  }

  if (!Object.hasOwn(metadata, "reviewed_parameters")) return item.owner_user_id === null;

  const snapshot = readRecord(readRecord(metadata.reviewed_parameters)?.work_item);
  return !!snapshot && matchesIdentifier(snapshot.company_id, item.company_id) &&
    matchesIdentifier(snapshot.work_item_id, item.work_item_id) &&
    Object.hasOwn(snapshot, "owner_agent_id") && matchesIdentifier(snapshot.owner_agent_id, item.owner_agent_id) &&
    (Object.hasOwn(snapshot, "owner_user_id")
      ? matchesIdentifier(snapshot.owner_user_id, item.owner_user_id)
      : item.owner_user_id === null);
}

function reviewTime(value: string): string | undefined {
  const timestamp = readUtcTimestamp(value);
  if (!timestamp) return undefined;
  const [seconds, fraction = ""] = timestamp.replace(/(?:Z|\+00:00)$/, "").split(".");
  return seconds + fraction.padEnd(6, "0");
}

export function selectWorkItemExecutionReview(
  item: WorkScope,
  approvals: readonly Review[],
  approvedWork?: ApprovedWork,
  unconfirmedKey?: string,
) {
  const matchesTarget = (review: Review) => !approvedWork || (
    item.work_item_id === approvedWork.workItemId &&
    (item.goal_id === undefined || item.goal_id === approvedWork.goalId) &&
    review.approval_id === approvedWork.approvalId &&
    review.goal_id === approvedWork.goalId &&
    review.metadata.execution_namespace === "work_item_run"
  );
  const blockedExecutionKeys = new Set<string>();
  const latestReviews = new Map<string, { review: Review; time: string; tied: boolean }>();
  let approvedWithoutKey = false;
  for (const review of approvals) {
    if (review.company_id !== item.company_id || review.work_item_id !== item.work_item_id) continue;

    const { metadata } = review;
    if (metadata.execution_namespace === "manual_wakeup") continue;
    const key = metadata.execution_key;
    const consumed = Object.hasOwn(metadata, "consumed_execution_id");
    if (typeof key !== "string" || !key) {
      approvedWithoutKey ||= review.status === "approved" && !consumed &&
        matchesTarget(review) && matchesOwnerAndExecutor(review, item);
      continue;
    }
    const time = reviewTime(review.created_at);
    const replay = approvedWork && key === unconfirmedKey && matchesTarget(review) &&
      readIdentifier(metadata.consumed_execution_id);
    if ((consumed && !replay) || !time) blockedExecutionKeys.add(key);
    if (!time) continue;
    const latest = latestReviews.get(key);
    if (!latest || time > latest.time) {
      latestReviews.set(key, { review, time, tied: false });
    } else if (time === latest.time) {
      latest.tied = true;
    }
  }

  let approvedExecutionKey: string | undefined;
  for (const [key, { review, tied }] of latestReviews) {
    if (tied || review.status !== "approved" || !matchesOwnerAndExecutor(review, item)) {
      blockedExecutionKeys.add(key);
    } else if (!blockedExecutionKeys.has(key) && matchesTarget(review) && (!approvedWork || readIdentifier(key))) {
      approvedExecutionKey ??= key;
    }
  }
  return { approvedExecutionKey, approvedWithoutKey, blockedExecutionKeys };
}

export function isPendingWorkItemApproval(approval: ControlPlaneApproval): boolean {
  return approval.status === "pending" && approval.metadata.execution_namespace === "work_item_run";
}

export function isPendingExecutionApproval(approval: ControlPlaneApproval): boolean {
  return isPendingWorkItemApproval(approval) ||
    (approval.status === "pending" && approval.metadata.execution_namespace === "manual_wakeup");
}

function readIdentifier(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() && !withheldValue.test(value) ? value : undefined;
}

export function readWorkItemApprovalDetails(approval: ControlPlaneApproval) {
  if (!isPendingExecutionApproval(approval)) return undefined;

  const isManualWake = approval.metadata.execution_namespace === "manual_wakeup";
  const workItemId = readIdentifier(approval.work_item_id);
  const owner = isManualWake && !workItemId ? undefined : readRecord(approval.metadata.execution_work_owner);
  const agentId = owner?.owner_agent_id === null ? null : readIdentifier(owner?.owner_agent_id);
  const userId = owner?.owner_user_id === null ? null : readIdentifier(owner?.owner_user_id);
  const owners = owner && agentId !== undefined && userId !== undefined && (!isManualWake || Object.keys(owner).length === 2)
    ? { agentId, userId }
    : undefined;
  const { reviewed_adapter_type: adapter, cost_ceiling_usd: ceiling } = approval.metadata;

  return {
    isManualWake,
    approvalId: readIdentifier(approval.approval_id),
    companyId: readIdentifier(approval.company_id),
    workItemId,
    goalId: isManualWake ? readIdentifier(approval.goal_id) : undefined,
    executorId: readIdentifier(approval.source_agent_id),
    owners,
    adapter: typeof adapter === "string" && /^[a-z][a-z0-9_-]*$/.test(adapter) ? adapter : undefined,
    ceiling: typeof ceiling === "string" && /^(?:\d+(?:\.\d+)?|-0(?:\.0+)?)(?:[eE][+-]?\d+)?$/.test(ceiling) &&
      Number.isFinite(Number(ceiling)) ? ceiling : undefined,
    expiresAt: readUtcTimestamp(approval.expires_at),
  };
}
