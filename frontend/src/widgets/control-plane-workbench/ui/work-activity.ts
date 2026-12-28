import type { ControlPlaneTimelineItem } from "@/entities/control-plane";

type WorkActivityEntry = {
  title: string;
  status?: unknown;
  fields: [label: string, value: unknown][];
};

export function getWorkActivityEntry({ type, data }: ControlPlaneTimelineItem): WorkActivityEntry | undefined {
  switch (type) {
    case "agent_run":
      return {
        title: "statusLabels.agent_run",
        status: data.status,
        fields: [["run", data.run_id], ["agent", data.agent_id]],
      };
    case "approval":
      return {
        title: "statusLabels.approval",
        status: data.status,
        fields: [["approvalId", data.approval_id], ["run", data.run_id]],
      };
    case "decision":
      return {
        title: "statusLabels.decision",
        status: data.status,
        fields: [["statusLabels.decision", data.decision_id], ["run", data.run_id]],
      };
    case "artifact":
      return {
        title: "statusLabels.artifact",
        status: data.artifact_type,
        fields: [["artifactId", data.artifact_id], ["contentHash", data.content_hash], ["run", data.run_id]],
      };
    case "audit_event": {
      const { action, target_type: targetType, target_id: targetId, actor_id: actorId } = data;
      const detail = data.detail && typeof data.detail === "object"
        ? data.detail as Record<string, unknown>
        : undefined;

      if (targetType === "approval" && (action === "approval.granted" || action === "approval.rejected")) {
        return {
          title: action === "approval.granted" ? "approvalGranted" : "approvalRejected",
          fields: [["approvalId", targetId], ["recordedBy", actorId]],
        };
      }
      if (targetType === "artifact" && (action === "outcome.accepted" || action === "outcome.rejected")) {
        return {
          title: action === "outcome.accepted" ? "artifactAccepted" : "artifactRejected",
          fields: [
            ["artifactId", targetId],
            ["contentHash", detail?.artifact_hash],
            ["reviewId", detail?.acceptance_id],
            ["run", data.run_id],
            ["recordedBy", actorId],
          ],
        };
      }
      if (targetType === "work_item" && action === "work_item.created") {
        return {
          title: "workCreated",
          status: detail?.status,
          fields: [["scopeLabels.work_item", targetId], ["ownerAgent", detail?.owner_agent_id]],
        };
      }
      if (targetType === "work_item" && action === "work_item.updated") {
        if (detail?.command === "close") {
          return {
            title: "workClosed",
            status: detail.status,
            fields: [["scopeLabels.work_item", targetId], ["reviewId", detail.acceptance_id]],
          };
        }
        if (detail?.command === "reassign" || detail?.command === "block") {
          return {
            title: detail.command === "reassign" ? "workReassigned" : "workBlocked",
            status: detail.status,
            fields: [["scopeLabels.work_item", targetId], ["ownerAgent", detail.owner_agent_id]],
          };
        }
      }
    }
  }
  return undefined;
}
