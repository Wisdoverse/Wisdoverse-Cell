import { z } from "zod";

import type { ControlPlaneWorkItemRunResult } from "@/entities/control-plane/@x/requirement";
import { apiClient } from "@/lib/api/client";

const scopeId = z.string().regex(/^[a-zA-Z0-9_-]{1,48}$/);
const requirementId = z.string().regex(/^[a-zA-Z0-9_-]{1,32}$/);
const sha256 = z.string().regex(/^[a-f0-9]{64}$/);

export interface NativeDeliveryScope {
  company_id: string;
  goal_id: string;
  work_item_id: string;
}

interface NativeIntakeResult {
  binding: NativeIntakeBinding;
  requirementIds: string[];
}

const runBinding = z.object({
  run_id: scopeId,
  company_id: scopeId,
  goal_id: scopeId,
  work_item_id: scopeId,
  agent_id: z.literal("requirement-manager"),
  status: z.literal("succeeded"),
});

const intakeOutput = z.object({
  adapter: z.literal("http"),
  status: z.literal("recorded"),
  native_request_hash: sha256,
  response: z.object({
    native_result: z.object({ requirement_ids: z.array(requirementId).min(1) }),
  }),
});

const completionEvent = z.object({
  event_type: z.literal("agent.wakeup-completed"),
  source_agent: z.literal("requirement-manager"),
  payload: runBinding.extend({ output: intakeOutput }),
});

function readIntake(run: unknown, output: unknown, scope: NativeDeliveryScope): NativeIntakeResult | undefined {
  const identity = runBinding.safeParse(run);
  const recorded = intakeOutput.safeParse(output);
  if (!identity.success || !recorded.success) return;

  const value = identity.data;
  if (value.company_id !== scope.company_id || value.goal_id !== scope.goal_id || value.work_item_id !== scope.work_item_id) return;
  return {
    binding: { control_plane_run_id: value.run_id, native_request_hash: recorded.data.native_request_hash },
    requirementIds: [...new Set(recorded.data.response.native_result.requirement_ids)],
  };
}

export function readNativeIntakeResponse(result: ControlPlaneWorkItemRunResult, scope: NativeDeliveryScope) {
  const output = readIntake(result?.run, result?.output, scope);
  const saved = readNativeIntakeRun(result?.run, scope);
  if (!output || !saved || !sameBinding(output.binding, saved.binding)) return;
  if (
    output.requirementIds.length !== saved.requirementIds.length ||
    output.requirementIds.some((id) => !saved.requirementIds.includes(id))
  ) return;
  return saved;
}

export function readNativeIntakeRun(run: ControlPlaneWorkItemRunResult["run"] | undefined, scope: NativeDeliveryScope) {
  // The saved completion event makes review available again after navigation.
  const event = completionEvent.safeParse(run && "output_events" in run ? run.output_events?.at(-1) : undefined);
  if (!event.success || event.data.payload.run_id !== run?.run_id) return;
  if (!readIntake(event.data.payload, event.data.payload.output, scope)) return;
  return readIntake(run, event.data.payload.output, scope);
}

const nativeIntake = z.object({
  control_plane_run_id: scopeId,
  native_request_hash: sha256,
});

export type NativeIntakeBinding = z.infer<typeof nativeIntake>;

function sameBinding(received: NativeIntakeBinding, expected: NativeIntakeBinding): boolean {
  return received.control_plane_run_id === expected.control_plane_run_id &&
    received.native_request_hash === expected.native_request_hash;
}

const deliveryReview = z.object({
  requirement_id: requirementId,
  company_id: scopeId,
  title: z.string(),
  description: z.string(),
  status: z.enum(["pending", "confirmed", "rejected", "changed"]),
  confirmed_by: z.string().nullable(),
  handoff_wp_id: z.number().int().positive().optional(),
  requirement_hash: sha256,
  native_intake: nativeIntake,
});

export type NativeDeliveryReview = z.infer<typeof deliveryReview>;

export interface NativeReviewCommand extends NativeDeliveryScope {
  requirement_hash: string;
  native_intake: NativeIntakeBinding;
}

export interface NativeHandoffRequest extends NativeReviewCommand {
  project_id: number;
  wp_id: number;
  reason: string;
}

const deliveryReceipt = z.object({
  requirement_id: requirementId,
  company_id: scopeId,
  goal_id: scopeId,
  work_item_id: scopeId,
  requirement_hash: sha256,
  project_id: z.number().int().positive(),
  wp_id: z.number().int().positive(),
  event_id: scopeId,
  status: z.literal("queued_for_decomposition"),
  native_intake: nativeIntake,
});

export async function getNativeDeliveryReview(
  id: string, scope: NativeDeliveryScope, binding: NativeIntakeBinding,
): Promise<NativeDeliveryReview> {
  const response = await apiClient.get<unknown>(`/requirements/${encodeURIComponent(id)}/delivery-review`, {
    control_plane_run_id: binding.control_plane_run_id,
    goal_id: scope.goal_id,
    work_item_id: scope.work_item_id,
  });
  const result = deliveryReview.parse(response);
  if (result.requirement_id !== id || result.company_id !== scope.company_id || !sameBinding(result.native_intake, binding)) {
    throw new Error("Unbound requirement review.");
  }
  return result;
}

export async function confirmNativeDelivery(id: string, body: NativeReviewCommand): Promise<void> {
  const response = await apiClient.put<unknown>(`/requirements/${encodeURIComponent(id)}/delivery-confirm`, body);
  const result = deliveryReview.parse(response);
  if (
    result.requirement_id !== id || result.company_id !== body.company_id ||
    !sameBinding(result.native_intake, body.native_intake) || result.requirement_hash !== body.requirement_hash ||
    result.status !== "confirmed" || !result.confirmed_by?.trim()
  ) {
    throw new Error("Unbound requirement confirmation.");
  }
}

export async function queueNativeDelivery(id: string, body: NativeHandoffRequest): Promise<void> {
  const response = await apiClient.post<unknown>(`/requirements/${encodeURIComponent(id)}/delivery-handoff`, body);
  const result = deliveryReceipt.parse(response);
  if (
    result.requirement_id !== id || result.company_id !== body.company_id ||
    result.goal_id !== body.goal_id || result.work_item_id !== body.work_item_id ||
    result.requirement_hash !== body.requirement_hash || result.project_id !== body.project_id ||
    result.wp_id !== body.wp_id || !sameBinding(result.native_intake, body.native_intake)
  ) {
    throw new Error("Unbound delivery receipt.");
  }
}
