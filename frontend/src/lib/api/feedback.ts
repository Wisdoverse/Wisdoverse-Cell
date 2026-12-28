import { z } from "zod";

import { apiClient } from "./client";
import type { BatchOperationResponse, Requirement } from "./types";

export function confirmRequirement(
  id: string,
  confirmedBy: string,
): Promise<Requirement> {
  return apiClient.put<Requirement>(`/requirements/${id}/confirm`, {
    confirmed_by: confirmedBy,
  });
}

export function rejectRequirement(
  id: string,
  reason: string,
  rejectedBy?: string,
): Promise<Requirement> {
  return apiClient.put<Requirement>(`/requirements/${id}/reject`, {
    reason,
    rejected_by: rejectedBy,
  });
}

const batchResponse = z.object({
  total: z.number(),
  succeeded: z.number(),
  failed: z.number(),
  results: z.array(z.object({
    requirement_id: z.string(),
    success: z.boolean(),
    error: z.string().nullish(),
  })),
});

async function postBatchDecision(
  action: "confirm" | "reject",
  ids: string[],
  decision: { confirmed_by: string } | { rejected_by: string; reason: string },
): Promise<BatchOperationResponse> {
  const parsed = batchResponse.safeParse(await apiClient.post<unknown>(
    `/requirements/batch/${action}`,
    { requirement_ids: ids, ...decision },
  ));
  if (!parsed.success) throw new Error("Invalid batch decision response");

  const { total, succeeded, failed, results } = parsed.data;
  const expectedIds = new Set(ids);
  if (
    total !== ids.length ||
    results.length !== total ||
    !results.every(({ requirement_id }) => expectedIds.delete(requirement_id)) ||
    results.filter(({ success }) => success).length !== succeeded ||
    total - succeeded !== failed
  ) {
    throw new Error("Invalid batch decision response");
  }
  return parsed.data;
}

export function batchConfirm(ids: string[]): Promise<BatchOperationResponse> {
  return postBatchDecision("confirm", ids, { confirmed_by: "user" });
}

export function batchReject(ids: string[], reason: string): Promise<BatchOperationResponse> {
  return postBatchDecision("reject", ids, { rejected_by: "user", reason: reason.trim() });
}
