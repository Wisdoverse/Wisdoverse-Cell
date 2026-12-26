import { z } from "zod";

import type { ControlPlaneApproval } from "./types";
import { readUtcTimestamp } from "./utc-timestamp";

const workPackageId = z.number().int().positive().max(2_147_483_647);
const subject = (limit: number) => z.string().refine((value) => {
  if (value.length > limit * 2) return false;
  const codePoints = [...value];
  return codePoints.length <= limit &&
    codePoints.some((char) => !/\p{White_Space}/u.test(char) && !(char >= "\u001c" && char <= "\u001f"));
});

const nativeWbsReview = z.strictObject({
  version: z.literal(1),
  project_id: workPackageId,
  parent_wp_id: workPackageId,
  intent_hash: z.string().length(64).regex(/^[0-9a-f]+$/),
  stories: z.array(z.strictObject({
    subject: subject(2000),
    estimated_hours: z.literal([8, 16, 24, 32, 40]),
    tasks: z.array(z.strictObject({
      subject: subject(200),
      estimated_hours: z.number().int().min(1).max(16),
    })).min(1).max(10),
  })).min(1).max(8),
});

export type NativeWbsReview = z.infer<typeof nativeWbsReview>;

export function readNativeWbsReview(
  approval: ControlPlaneApproval,
): NativeWbsReview | null | undefined {
  const { metadata } = approval;
  if (!Object.hasOwn(metadata, "native_wbs_review")) return undefined;

  const parsed = nativeWbsReview.safeParse(metadata.native_wbs_review);
  if (!parsed.success) return null;

  const plan = parsed.data;
  const resources = [
    `openproject:project:${plan.project_id}`,
    `openproject:wp:${plan.parent_wp_id}`,
    `pjm:wbs:sha256:${plan.intent_hash}`,
  ];
  if (
    Object.hasOwn(metadata, "heartbeat_review_version") ||
    metadata.execution_namespace === "scheduled_heartbeat" ||
    Object.hasOwn(metadata, "execution_intent_hash") ||
    Object.hasOwn(metadata, "consumed_execution_id") ||
    Object.hasOwn(metadata, "reviewed_intent_hash") ||
    approval.status !== "pending" ||
    approval.category !== "customer" ||
    approval.requested_by !== "agent:pjm-agent" ||
    approval.source_agent_id !== "pjm-agent" ||
    approval.proposed_action !== `Write approved decomposition for OP WP#${plan.parent_wp_id}` ||
    ![approval.company_id, approval.goal_id, approval.work_item_id, approval.run_id, approval.trace_id].every(
      (id) => typeof id === "string" && id.trim(),
    ) ||
    (approval.expires_at !== null && readUtcTimestamp(approval.expires_at) === null) ||
    !Array.isArray(approval.affected_resources) ||
    approval.affected_resources.length !== resources.length ||
    !resources.every((resource, index) => approval.affected_resources[index] === resource)
  ) {
    return null;
  }

  return plan;
}
