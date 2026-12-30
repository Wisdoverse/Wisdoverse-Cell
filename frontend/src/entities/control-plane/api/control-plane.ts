import { z } from "zod";

import { apiClient } from "@/lib/api/client";

import type {
  ControlPlaneApprovalListResponse,
  ControlPlaneArtifactListResponse,
  ControlPlaneBudgetPolicy,
  ControlPlaneBudgetPolicyListResponse,
  ControlPlaneBudgetUsageListResponse,
  ControlPlaneDecisionListResponse,
  ControlPlaneEvolutionProposal,
  ControlPlaneEvolutionProposalListResponse,
  ControlPlaneGoalListResponse,
  ControlPlaneOperatingMetrics,
  ControlPlaneRunListResponse,
  ControlPlaneTimelineResponse,
  ControlPlaneWorkItemActivityResponse,
  ControlPlaneWorkItemListResponse,
  BudgetPeriod,
  BudgetPolicyStatus,
  BudgetScope,
  EvolutionApprovalState,
  EvolutionRolloutState,
  EvolutionTier,
  UnresolvedExecutionListResponse,
  WorkItemStatus,
} from "../model/types";

export interface ControlPlaneGoalFilters {
  status?: string;
  owner_agent_id?: string;
  owner_user_id?: string;
  search?: string;
  limit?: number;
}

export interface ControlPlaneGoalCreateRequest {
  company_id?: string;
  title: string;
  description?: string;
  status?: string;
  owner_agent_id?: string;
  owner_user_id?: string;
  success_metric?: string;
  target_value?: number;
  current_value?: number;
  tags?: string[];
  created_by?: string;
  metadata?: Record<string, unknown>;
}

export interface ControlPlaneWorkItemFilters {
  status?: string;
  priority?: string;
  goal_id?: string;
  owner_agent_id?: string;
  owner_user_id?: string;
  search?: string;
  limit?: number;
}

export interface ControlPlaneWorkItemCreateRequest {
  company_id?: string;
  title: string;
  description?: string;
  status?: string;
  priority?: string;
  goal_id?: string;
  owner_agent_id?: string;
  owner_user_id?: string;
  source?: string;
  external_ref?: string;
  dependencies?: string[];
  approval_required?: boolean;
  created_by?: string;
  metadata?: Record<string, unknown>;
}

export interface ControlPlaneWorkItemStatusUpdateRequest {
  company_id?: string;
  status: WorkItemStatus;
  owner_agent_id?: string;
  owner_user_id?: string;
  actor_id?: string;
}

export interface ControlPlaneRunFilters {
  status?: string;
  agent_id?: string;
  trace_id?: string;
  goal_id?: string;
  work_item_id?: string;
  limit?: number;
}

export interface ControlPlaneEvidenceFilters {
  status?: string;
  run_id?: string;
  trace_id?: string;
  goal_id?: string;
  work_item_id?: string;
  limit?: number;
}

export interface ControlPlaneArtifactFilters {
  artifact_type?: string;
  run_id?: string;
  goal_id?: string;
  work_item_id?: string;
  created_by_agent_id?: string;
  limit?: number;
}

export interface ControlPlaneEvolutionProposalFilters {
  tier?: EvolutionTier;
  approval_state?: EvolutionApprovalState;
  rollout_state?: EvolutionRolloutState;
  scope?: string;
  limit?: number;
}

export interface ControlPlaneBudgetPolicyFilters {
  scope?: BudgetScope;
  scope_id?: string;
  period?: BudgetPeriod;
  status?: BudgetPolicyStatus;
  limit?: number;
}

export interface ControlPlaneBudgetPolicyCreateRequest {
  company_id?: string;
  scope: BudgetScope;
  period: BudgetPeriod;
  limit_usd: number;
  scope_id?: string;
  warning_threshold?: number;
  status?: BudgetPolicyStatus;
  model_allowlist?: string[];
  created_by?: string;
  metadata?: Record<string, unknown>;
}

export interface ControlPlaneBudgetPolicyUpdateRequest {
  limit_usd?: number;
  warning_threshold?: number;
  status?: BudgetPolicyStatus;
  model_allowlist?: string[];
  actor_id?: string;
  metadata?: Record<string, unknown>;
}

export interface ControlPlaneApprovalActionRequest {
  resolved_by?: string;
  reviewed_intent_hash?: string;
}

export interface ControlPlaneWorkItemRunRequest {
  company_id?: string;
  agent_id?: string;
  input?: Record<string, unknown>;
  actor_id?: string;
  trace_id?: string;
  idempotency_key?: string;
}

export interface ControlPlaneWorkItemReassignRequest {
  company_id?: string;
  owner_agent_id?: string;
  owner_user_id?: string;
  actor_id?: string;
  reason?: string;
}

export interface ControlPlaneWorkItemBlockRequest {
  company_id?: string;
  reason: string;
  actor_id?: string;
}

export interface ControlPlaneWorkItemCloseRequest {
  company_id?: string;
  status?: WorkItemStatus;
  actor_id?: string;
  reason?: string;
  expected_acceptance_id?: string;
}

export interface ControlPlaneWorkItemAcceptRequest {
  company_id?: string;
  artifact_id: string;
  actor_id: string;
  verdict: "accepted" | "rejected";
  reason: string;
}

export interface ControlPlaneWorkItemRunResult {
  work_item: ControlPlaneWorkItemListResponse["work_items"][number];
  run: ControlPlaneRunListResponse["runs"][number] | { run_id: string };
  output?: unknown;
  evidence_artifact_id?: string | null;
}

export function runControlPlaneWorkItem(
  workItemId: string,
  payload: ControlPlaneWorkItemRunRequest,
): Promise<ControlPlaneWorkItemRunResult> {
  const path = `/control-plane/work-items/${workItemId}/run`;
  if (payload.agent_id === "requirement-manager" && payload.input?.action === "ingest") {
    return apiClient.post(path, payload, 120_000);
  }
  return apiClient.post(path, payload);
}

export function retryControlPlaneWorkItem(
  workItemId: string,
  payload: ControlPlaneWorkItemRunRequest,
): Promise<ControlPlaneWorkItemRunResult> {
  return apiClient.post(`/control-plane/work-items/${workItemId}/retry`, payload);
}

export function reassignControlPlaneWorkItem(
  workItemId: string,
  payload: ControlPlaneWorkItemReassignRequest,
): Promise<ControlPlaneWorkItemListResponse["work_items"][number]> {
  return apiClient.post(`/control-plane/work-items/${workItemId}/reassign`, payload);
}

export function blockControlPlaneWorkItem(
  workItemId: string,
  payload: ControlPlaneWorkItemBlockRequest,
): Promise<ControlPlaneWorkItemListResponse["work_items"][number]> {
  return apiClient.post(`/control-plane/work-items/${workItemId}/block`, payload);
}

export function closeControlPlaneWorkItem(
  workItemId: string,
  payload: ControlPlaneWorkItemCloseRequest,
): Promise<ControlPlaneWorkItemListResponse["work_items"][number]> {
  return apiClient.post(`/control-plane/work-items/${workItemId}/close`, payload);
}

export function acceptControlPlaneWorkItemArtifact(
  workItemId: string,
  payload: ControlPlaneWorkItemAcceptRequest,
): Promise<{ work_item: ControlPlaneWorkItemListResponse["work_items"][number]; acceptance: Record<string, unknown> }> {
  return apiClient.post(`/control-plane/work-items/${workItemId}/accept`, payload);
}

export function listControlPlaneGoals(
  filters?: ControlPlaneGoalFilters,
): Promise<ControlPlaneGoalListResponse> {
  return apiClient.get<ControlPlaneGoalListResponse>(
    "/control-plane/goals",
    filters,
  );
}

export function getControlPlaneGoal(goalId: string): Promise<ControlPlaneGoalListResponse["goals"][number]> {
  return apiClient.get(`/control-plane/goals/${encodeURIComponent(goalId)}`);
}

export function createControlPlaneGoal(
  payload: ControlPlaneGoalCreateRequest,
): Promise<ControlPlaneGoalListResponse["goals"][number]> {
  return apiClient.post<ControlPlaneGoalListResponse["goals"][number]>(
    "/control-plane/goals",
    payload,
  );
}

export function listControlPlaneWorkItems(
  filters?: ControlPlaneWorkItemFilters,
): Promise<ControlPlaneWorkItemListResponse> {
  return apiClient.get<ControlPlaneWorkItemListResponse>(
    "/control-plane/work-items",
    filters,
  );
}

export function getControlPlaneWorkItem(workItemId: string): Promise<ControlPlaneWorkItemListResponse["work_items"][number]> {
  return apiClient.get(`/control-plane/work-items/${encodeURIComponent(workItemId)}`);
}

export function createControlPlaneWorkItem(
  payload: ControlPlaneWorkItemCreateRequest,
): Promise<ControlPlaneWorkItemListResponse["work_items"][number]> {
  return apiClient.post<ControlPlaneWorkItemListResponse["work_items"][number]>(
    "/control-plane/work-items",
    payload,
  );
}

export function updateControlPlaneWorkItemStatus(
  workItemId: string,
  payload: ControlPlaneWorkItemStatusUpdateRequest,
): Promise<ControlPlaneWorkItemListResponse["work_items"][number]> {
  const { company_id, ...body } = payload;
  return apiClient.patch<ControlPlaneWorkItemListResponse["work_items"][number]>(
    `/control-plane/work-items/${workItemId}/status${company_id ? `?company_id=${encodeURIComponent(company_id)}` : ""}`,
    body,
  );
}

export function listControlPlaneRuns(
  filters?: ControlPlaneRunFilters,
): Promise<ControlPlaneRunListResponse> {
  return apiClient.get<ControlPlaneRunListResponse>(
    "/control-plane/runs",
    filters,
  );
}

export function listUnresolvedExecutions(
  companyId: string,
  cursor?: string,
): Promise<UnresolvedExecutionListResponse> {
  return apiClient.get<UnresolvedExecutionListResponse>(
    "/control-plane/executions/unresolved",
    { company_id: companyId, cursor },
  );
}

export function getControlPlaneOperatingMetrics(companyId?: string): Promise<ControlPlaneOperatingMetrics> {
  return apiClient.get<ControlPlaneOperatingMetrics>(
    "/control-plane/operating-metrics",
    companyId ? { company_id: companyId } : undefined,
  );
}

export function listControlPlaneDecisions(
  filters?: ControlPlaneEvidenceFilters,
): Promise<ControlPlaneDecisionListResponse> {
  return apiClient.get<ControlPlaneDecisionListResponse>(
    "/control-plane/decisions",
    filters,
  );
}

export function listControlPlaneArtifacts(
  filters?: ControlPlaneArtifactFilters,
): Promise<ControlPlaneArtifactListResponse> {
  return apiClient.get<ControlPlaneArtifactListResponse>(
    "/control-plane/artifacts",
    filters,
  );
}

export function listControlPlaneEvolutionProposals(
  filters?: ControlPlaneEvolutionProposalFilters,
): Promise<ControlPlaneEvolutionProposalListResponse> {
  return apiClient.get<ControlPlaneEvolutionProposalListResponse>(
    "/control-plane/evolution-proposals",
    filters,
  );
}

export function getControlPlaneEvolutionProposal(proposalId: string, companyId: string) {
  return apiClient.get<ControlPlaneEvolutionProposal>(
    `/control-plane/evolution-proposals/${encodeURIComponent(proposalId)}`,
    { company_id: companyId },
  );
}

export function listControlPlaneApprovals(
  filters?: Pick<
    ControlPlaneEvidenceFilters,
    "status" | "run_id" | "trace_id" | "work_item_id" | "limit"
  > & { company_id?: string; cursor?: string },
): Promise<ControlPlaneApprovalListResponse> {
  return apiClient.get<ControlPlaneApprovalListResponse>(
    "/control-plane/approvals",
    filters,
  );
}

export function approveControlPlaneApproval(
  approvalId: string,
  payload: ControlPlaneApprovalActionRequest = {},
): Promise<Record<string, unknown>> {
  return apiClient.post<Record<string, unknown>>(
    `/control-plane/approvals/${approvalId}/approve`,
    payload,
  );
}

export function rejectControlPlaneApproval(
  approvalId: string,
  payload: ControlPlaneApprovalActionRequest = {},
): Promise<Record<string, unknown>> {
  return apiClient.post<Record<string, unknown>>(
    `/control-plane/approvals/${approvalId}/reject`,
    payload,
  );
}

export function listControlPlaneBudgetPolicies(
  filters?: ControlPlaneBudgetPolicyFilters,
): Promise<ControlPlaneBudgetPolicyListResponse> {
  return apiClient.get<ControlPlaneBudgetPolicyListResponse>(
    "/control-plane/budgets/policies",
    filters,
  );
}

export function createControlPlaneBudgetPolicy(
  payload: ControlPlaneBudgetPolicyCreateRequest,
): Promise<ControlPlaneBudgetPolicy> {
  return apiClient.post<ControlPlaneBudgetPolicy>(
    "/control-plane/budgets/policies",
    payload,
  );
}

export function updateControlPlaneBudgetPolicy(
  budgetId: string,
  payload: ControlPlaneBudgetPolicyUpdateRequest,
): Promise<ControlPlaneBudgetPolicy> {
  return apiClient.patch<ControlPlaneBudgetPolicy>(
    `/control-plane/budgets/policies/${budgetId}`,
    payload,
  );
}

export function listControlPlaneBudgetUsage(
  filters?: Pick<ControlPlaneEvidenceFilters, "run_id" | "trace_id" | "limit"> & {
    budget_id?: string;
  },
): Promise<ControlPlaneBudgetUsageListResponse> {
  return apiClient.get<ControlPlaneBudgetUsageListResponse>(
    "/control-plane/budgets/usage",
    filters,
  );
}

export function getControlPlaneTimeline(filters: {
  run_id?: string;
  trace_id?: string;
  limit?: number;
}): Promise<ControlPlaneTimelineResponse> {
  return apiClient.get<ControlPlaneTimelineResponse>(
    "/control-plane/timeline",
    filters,
  );
}

export const WORK_ACTIVITY_LIMIT = 100;

const activityRunCount = z.number().int().nonnegative();
const workActivityCost = z.object({
  run_count: activityRunCount,
  cost_usd: z.number().nonnegative(),
  estimated_run_count: activityRunCount,
  unmetered_run_count: activityRunCount,
}).refine(({ run_count, cost_usd, estimated_run_count, unmetered_run_count }) =>
  estimated_run_count <= run_count &&
  unmetered_run_count <= run_count &&
  (cost_usd === 0 || unmetered_run_count < run_count),
);

export async function getControlPlaneWorkItemActivity(
  workItemId: string,
  companyId: string,
): Promise<ControlPlaneWorkItemActivityResponse> {
  const result = await apiClient.get<Omit<ControlPlaneWorkItemActivityResponse, "cost_summary"> & { cost_summary?: unknown }>(
    `/control-plane/work-items/${encodeURIComponent(workItemId)}/activity`,
    { company_id: companyId, limit: WORK_ACTIVITY_LIMIT },
  );
  if (
    result?.work_item?.company_id !== companyId ||
    result.work_item.work_item_id !== workItemId ||
    !Array.isArray(result.activity) ||
    result.activity.length > WORK_ACTIVITY_LIMIT ||
    result.activity.some((row) =>
      row?.data?.company_id !== companyId || row.data.work_item_id !== workItemId,
    )
  ) {
    throw new Error("Work activity response does not match the requested work item");
  }
  const { cost_summary, ...activity } = result;
  const cost = workActivityCost.safeParse(cost_summary);
  return cost.success ? { ...activity, cost_summary: cost.data } : activity;
}
