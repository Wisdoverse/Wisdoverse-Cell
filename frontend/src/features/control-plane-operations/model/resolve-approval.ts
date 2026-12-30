import {
  approveControlPlaneApproval,
  isPendingExecutionApproval,
  isPendingWorkItemApproval,
  rejectControlPlaneApproval,
  type ControlPlaneApproval,
} from "@/entities/control-plane";
import { ApiClientError } from "@/lib/api/client";

export function isWorkItemApprovalOwnerConflict(approval: ControlPlaneApproval | undefined, error: unknown) {
  return error instanceof ApiClientError && error.status === 409 && error.detail === "work_item_owner_changed" &&
    approval !== undefined && isPendingExecutionApproval(approval) &&
    (Boolean(approval.work_item_id) || isPendingWorkItemApproval(approval));
}

export function resolveApproval(
  approvalId: string,
  decision: "approve" | "reject",
  reviewedIntentHash?: string,
) {
  if (decision === "reject") {
    return rejectControlPlaneApproval(approvalId, { resolved_by: "human:operator" });
  }
  return approveControlPlaneApproval(
    approvalId,
    reviewedIntentHash === undefined
      ? { resolved_by: "human:operator" }
      : { reviewed_intent_hash: reviewedIntentHash },
  );
}
