import { z } from "zod";

import { apiClient, ApiClientError } from "@/lib/api/client";

const id = z.string().min(1).max(96);
const wp = z.number().int().positive();
const digest = z.string().regex(/^[0-9a-f]{64}$/);
const commit = z.string().regex(/^[0-9a-f]{40}$/);

const child = z.object({
  child_wp_id: wp,
  status: z.enum(["pending", "planning", "awaiting_approval", "executing", "security_scanning", "mr_creating", "mr_created", "qa_triggered", "reviewing", "completed", "failed", "expired", "conflict", "reconciliation_required"]),
  task_id: id.nullable(),
  workflow_id: id.nullable(),
  cost: z.object({ status: z.literal("unknown") }),
  forge_source_provenance: z.literal("unverified").nullable(),
  qa_receipt: z.object({
    run_id: id,
    gitlab_project_id: wp,
    mr_iid: wp,
    verdict: z.enum(["PASS", "FAIL"]),
    source_evidence: z.object({
      head_sha: commit,
      runtime_target: z.string().min(1).max(128),
      scope: z.literal("runtime-python-l0"),
      files_checked: wp,
      report_sha256: digest,
      manifest_sha256: digest,
    }),
  }).nullable(),
});

const delivery = z.object({
  company_id: id,
  goal_id: id,
  work_item_id: id,
  intake_run_id: id,
  parent_wp_id: wp,
  delivery_run_id: id.nullable(),
  wbs_approval_id: id.nullable(),
  dev_handoff_event_id: id.nullable(),
  child_wp_ids: z.array(wp).max(100),
  children: z.array(child).max(100),
  status: z.enum([
    "pending_approval", "ready_for_release", "writing", "rejected",
    "reconciliation_required", "released", "ready_to_complete", "completed",
  ]),
  evidence_artifact_id: id.nullable(),
  evidence_artifact_hash: digest.nullable(),
});

export type ParentDelivery = z.infer<typeof delivery>;
export type ParentDeliveryScope = Pick<ParentDelivery,
  "company_id" | "goal_id" | "work_item_id" | "intake_run_id" | "parent_wp_id">;

export class ParentDeliveryCommandUnconfirmed extends Error {}

function isAmbiguousResponse(error: unknown): boolean {
  return error instanceof TypeError || (error instanceof ApiClientError && (
    error.status === 408 || (error.status >= 500 && error.status < 600) ||
    (error.status >= 200 && error.status < 300)
  ));
}

export async function inspectParentDelivery(
  scope: ParentDeliveryScope, command?: "start" | "complete",
): Promise<ParentDelivery> {
  const path = `/control-plane/work-items/${encodeURIComponent(scope.work_item_id)}/delivery`;
  const selectors = { company_id: scope.company_id, intake_run_id: scope.intake_run_id, parent_wp_id: scope.parent_wp_id };
  let response: unknown;
  try {
    response = command
      ? await apiClient.post<unknown>(`${path}/${command}`, selectors)
      : await apiClient.get<unknown>(path, selectors);
  } catch (error) {
    if (command && isAmbiguousResponse(error)) {
      throw new ParentDeliveryCommandUnconfirmed("Parent delivery command result unconfirmed.", { cause: error });
    }
    throw error;
  }
  const view = delivery.parse(response);
  if (view.company_id !== scope.company_id || view.goal_id !== scope.goal_id ||
      view.work_item_id !== scope.work_item_id || view.intake_run_id !== scope.intake_run_id ||
      view.parent_wp_id !== scope.parent_wp_id) {
    throw new Error("Unbound parent delivery.");
  }
  return view;
}
