import { approveControlPlaneApproval, rejectControlPlaneApproval } from "@/entities/control-plane";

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
