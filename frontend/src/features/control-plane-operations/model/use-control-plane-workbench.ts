"use client";

import Decimal from "decimal.js-light";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import useSWR, { useSWRConfig } from "swr";

import {
  acceptControlPlaneWorkItemArtifact,
  blockControlPlaneWorkItem,
  closeControlPlaneWorkItem,
  createControlPlaneBudgetPolicy,
  createControlPlaneGoal,
  createControlPlaneWorkItem,
  getControlPlaneTimeline,
  getControlPlaneWorkItemActivity,
  listControlPlaneApprovals,
  listControlPlaneArtifacts,
  listControlPlaneBudgetPolicies,
  listControlPlaneBudgetUsage,
  listControlPlaneDecisions,
  listControlPlaneEvolutionProposals,
  reassignControlPlaneWorkItem,
  retryControlPlaneWorkItem,
  runControlPlaneWorkItem,
  selectWorkItemExecutionReview,
  updateControlPlaneBudgetPolicy,
  updateControlPlaneWorkItemStatus,
  type ApprovedWork,
  type ControlPlaneBudgetPolicyCreateRequest,
  type ControlPlaneBudgetPolicyUpdateRequest,
  type ControlPlaneGoalCreateRequest,
  type ControlPlaneWorkItemCreateRequest,
  type ControlPlaneWorkItemStatusUpdateRequest,
  type ControlPlaneWorkItemAcceptRequest,
  type ControlPlaneWorkItemBlockRequest,
  type ControlPlaneWorkItemCloseRequest,
  type ControlPlaneWorkItemReassignRequest,
  type ControlPlaneWorkItemRunRequest,
  type ControlPlaneWorkItemRunResult,
} from "@/entities/control-plane";
import { useControlPlaneGoals, useControlPlaneRuns, useControlPlaneWorkItems } from "@/entities/control-plane";
import type {
  ControlPlaneAgentRun,
  ControlPlaneApprovalListResponse,
  ControlPlaneArtifactListResponse,
  ControlPlaneBudgetPolicyListResponse,
  ControlPlaneBudgetUsageListResponse,
  ControlPlaneDecisionListResponse,
  ControlPlaneEvolutionProposalListResponse,
  ControlPlaneGoal,
  ControlPlaneGoalListResponse,
  ControlPlaneTimelineResponse,
  ControlPlaneWorkbenchSummary,
  ControlPlaneWorkItem,
  ControlPlaneWorkItemListResponse,
  WorkItemStatus,
} from "@/entities/control-plane";
import { ApiClientError } from "@/lib/api/client";

import { isWorkItemApprovalOwnerConflict, resolveApproval } from "./resolve-approval";

const OPEN_WORK_STATUSES: WorkItemStatus[] = [
  "queued",
  "ready",
  "running",
  "blocked",
  "awaiting_approval",
  "failed",
];
const BUDGET_USAGE_LIMIT = 50;
const APPROVAL_HISTORY_LIMIT = 200;
const APPROVED_WORK_UNAVAILABLE = new Error("Approved work is unavailable");
const CREATION_UNCONFIRMED = "Creation unconfirmed";
// Match BudgetAmount's precision across the full range of finite USD charges.
const BudgetDecimal = Decimal.clone({ precision: 660 });

function isReceiptId(value: unknown): value is string {
  return typeof value === "string" && value.length > 0 && !/\s/.test(value);
}

function confirmCreation(
  receipt: ControlPlaneGoal | ControlPlaneWorkItem,
  id: unknown,
  payload: ControlPlaneGoalCreateRequest | ControlPlaneWorkItemCreateRequest,
  defaultCompanyId?: string,
): string {
  const companyId = payload.company_id ?? defaultCompanyId;
  if (
    !isReceiptId(id) ||
    typeof receipt?.company_id !== "string" ||
    !receipt.company_id.trim() ||
    (companyId !== undefined && receipt.company_id !== companyId) ||
    receipt.title !== payload.title.trim() ||
    (receipt.description ?? "") !== (payload.description?.trim() ?? "") ||
    receipt.owner_agent_id !== (payload.owner_agent_id?.trim() || null) ||
    receipt.owner_user_id !== (payload.owner_user_id?.trim() || null)
  ) {
    throw new Error(CREATION_UNCONFIRMED);
  }
  return id;
}

type ReviewedAcceptance = { acceptanceId: string; artifactId: string };
type WorkRequestCommand = "run" | "retry";
type WorkRequest = {
  command: WorkRequestCommand;
  approvalId?: string;
  workItem: ControlPlaneWorkItem;
  body: ControlPlaneWorkItemRunRequest;
  unconfirmed: boolean;
  pending?: Promise<ControlPlaneWorkItemRunResult>;
};

const SETTLED_EXECUTION_502_DETAILS = new Set([
  "agent_wakeup_failed",
  "executor_contract_invalid",
  "executor_cost_ceiling_exceeded",
  "executor_output_limit_exceeded",
  "http_executor_failed",
  "local_adapter_failed",
  "process_executor_failed",
]);

function workRequestScope({ company_id, work_item_id }: ControlPlaneWorkItem): string {
  return JSON.stringify([company_id, work_item_id]);
}

function matchesWorkRequest(request: WorkRequest, item: ControlPlaneWorkItem, approvedKey?: string): boolean {
  return request.workItem.owner_agent_id === item.owner_agent_id &&
    request.workItem.owner_user_id === item.owner_user_id &&
    request.workItem.approval_required === item.approval_required &&
    (approvedKey === undefined || approvedKey === request.body.idempotency_key);
}

function isWorkExecutionFailure(error: unknown): boolean {
  return error instanceof ApiClientError && (
    (error.status === 502 && SETTLED_EXECUTION_502_DETAILS.has(error.detail)) ||
    (error.status === 504 && error.detail === "local_adapter_timeout") ||
    (error.status === 409 && (error.detail === "previous_attempt_failed" || error.detail === "execution_terminated"))
  );
}

function requiresWorkItemReview(error: unknown): boolean {
  return error instanceof ApiClientError && (
    (error.status === 403 && error.detail === "execution_approval_required") ||
    (error.status === 409 && error.detail === "work_item_owner_changed")
  );
}

function isWorkRequestUnconfirmed(error: unknown, wasUnconfirmed: boolean): boolean {
  if (isWorkExecutionFailure(error) || requiresWorkItemReview(error)) return false;
  // A new refusal can precede lookup of the original execution.
  if (wasUnconfirmed || error instanceof TypeError) return true;
  return error instanceof ApiClientError && (
    error.status === 408 || (error.status >= 200 && error.status < 300) ||
    (error.status >= 500 && error.status < 600)
  );
}

export function withIdempotencyKey(
  payload: ControlPlaneWorkItemRunRequest,
  approvedExecutionKey?: string,
): ControlPlaneWorkItemRunRequest {
  return {
    ...payload,
    idempotency_key: payload.idempotency_key ?? approvedExecutionKey ?? globalThis.crypto.randomUUID(),
  };
}

function isOpenWorkItem(workItem: ControlPlaneWorkItem): boolean {
  return OPEN_WORK_STATUSES.includes(workItem.status);
}

export function pickLatestRun(
  runs: ControlPlaneAgentRun[],
  selectedRunId?: string,
): ControlPlaneAgentRun | undefined {
  if (selectedRunId) {
    const selected = runs.find((run) => run.run_id === selectedRunId);
    if (selected) return selected;
  }
  return runs[0];
}

export function summarizeControlPlaneWorkbench(input: {
  goals: ControlPlaneGoalListResponse | undefined;
  workItems: ControlPlaneWorkItemListResponse | undefined;
  approvals: ControlPlaneApprovalListResponse | undefined;
  budgetUsage: ControlPlaneBudgetUsageListResponse | undefined;
}): ControlPlaneWorkbenchSummary {
  const workItems = input.workItems?.work_items ?? [];
  const approvals = input.approvals?.approvals ?? [];
  const usage = input.budgetUsage?.usage ?? [];
  const charges = new Map<string, number>();
  for (const item of usage) {
    const executionId = item.metadata.execution_id;
    const key =
      typeof executionId === "string" && executionId.trim()
        ? JSON.stringify(["execution", item.company_id, item.run_id, executionId])
        : JSON.stringify(["usage", item.usage_id]);
    charges.set(key, Math.max(charges.get(key) ?? item.cost_usd, item.cost_usd));
  }

  return {
    goalCount: input.goals?.total ?? input.goals?.goals.length ?? 0,
    openWorkCount: workItems.filter(isOpenWorkItem).length,
    pendingApprovalCount: approvals.filter(
      (approval) => approval.status === "pending",
    ).length,
    costUsd: charges.size
      ? [...charges.values()]
          .reduce((total, cost) => total.plus(String(cost)), new BudgetDecimal(0))
          .toString()
      : null,
    costIsEstimate: usage.some(
      ({ metadata }) => metadata.charged_ceiling === true || metadata.cost_is_estimate === true,
    ),
    costMayBePartial: usage.length >= BUDGET_USAGE_LIMIT,
  };
}

export function useControlPlaneWorkbench(showWorkActivity = false, target?: ApprovedWork) {
  const [selectedGoalId, setSelectedGoalId] = useState(target?.goalId);
  const [selectedWorkItemId, setSelectedWorkItemId] = useState(target?.workItemId);
  const [selectedRunId, setSelectedRunId] = useState<string>();
  const [approvalActionId, setApprovalActionId] = useState<string>();
  const [goalActionId, setGoalActionId] = useState<string>();
  const [workItemActionId, setWorkItemActionId] = useState<string>();
  const [budgetPolicyActionId, setBudgetPolicyActionId] = useState<string>();
  const [refreshError, setRefreshError] = useState<unknown>();
  const selectionRevision = useRef(0);
  const [workItemActions, setWorkItemActions] = useState(
    () => new Map<string, { pending: number; error?: string }>(),
  );
  const [workItemReviews, setWorkItemReviews] = useState(
    () => new Map<string, { receipt: ReviewedAcceptance | null }>(),
  );
  const [workRequests, setWorkRequests] = useState(() => new Map<string, WorkRequest>());
  const currentWorkRequests = useRef(workRequests);
  const recordWorkRequest = useCallback((scope: string, entry?: WorkRequest) => {
    const requests = new Map(currentWorkRequests.current);
    if (entry) requests.set(scope, entry);
    else requests.delete(scope);
    currentWorkRequests.current = requests;
    setWorkRequests(requests);
  }, []);
  const discardChangedWorkRequest = useCallback((
    item: ControlPlaneWorkItem, expectedId = item?.work_item_id, expectedCompany = item?.company_id,
  ) => {
    if (!item || item.work_item_id !== expectedId || item.company_id !== expectedCompany ||
        typeof item.approval_required !== "boolean" ||
        (item.owner_agent_id !== null && typeof item.owner_agent_id !== "string") ||
        (item.owner_user_id !== null && typeof item.owner_user_id !== "string")) return;
    const scope = workRequestScope(item);
    const request = currentWorkRequests.current.get(scope);
    if (request && !matchesWorkRequest(request, item)) recordWorkRequest(scope);
  }, [recordWorkRequest]);

  const pinnedGoal = target && target.goalId === selectedGoalId ? target : undefined;
  const goalsQuery = useControlPlaneGoals({ limit: 100 }, pinnedGoal?.goalId);
  const goals = useMemo(() => goalsQuery.data?.goals ?? [], [goalsQuery.data]);
  const defaultCompanyId = goals[0]?.company_id;
  const activeGoalId = selectedGoalId ?? goals[0]?.goal_id;
  const selectedGoal = goals.find((goal) => goal.goal_id === activeGoalId);

  const workItemsQuery = useControlPlaneWorkItems(
    { goal_id: activeGoalId, limit: 100 },
    pinnedGoal ? {
      workItemId: pinnedGoal.workItemId,
      companyId: goalsQuery.error ? undefined : selectedGoal?.company_id,
    } : undefined,
  );
  const workItems = useMemo(
    () => pinnedGoal && workItemsQuery.error ? [] : workItemsQuery.data?.work_items ?? [],
    [pinnedGoal, workItemsQuery.data, workItemsQuery.error],
  );
  useEffect(() => {
    for (const item of workItems) discardChangedWorkRequest(item);
  }, [discardChangedWorkRequest, workItems]);
  const activeWorkItemId = selectedWorkItemId ?? workItems[0]?.work_item_id;
  const approvedWork = pinnedGoal && pinnedGoal.workItemId === activeWorkItemId ? pinnedGoal : undefined;
  const selectedWorkItem = workItems.find((workItem) => workItem.work_item_id === activeWorkItemId);
  const reviewedAcceptance = selectedWorkItem
    ? workItemReviews.get(JSON.stringify([selectedWorkItem.company_id, selectedWorkItem.work_item_id]))?.receipt
    : undefined;
  const activeWorkItemAction = activeWorkItemId === undefined
    ? undefined
    : workItemActions.get(activeWorkItemId);

  const runsQuery = useControlPlaneRuns({
    goal_id: activeGoalId,
    work_item_id: activeWorkItemId,
    limit: 50,
  });
  const runs = useMemo(() => runsQuery.data?.runs ?? [], [runsQuery.data]);
  const activeRun = pickLatestRun(runs, selectedRunId);
  const activeRunId = activeRun?.run_id;

  const decisionsQuery = useSWR<ControlPlaneDecisionListResponse>(
    activeGoalId || activeWorkItemId
      ? [
          "control-plane-decisions",
          activeGoalId,
          activeWorkItemId,
          activeRunId,
        ]
      : null,
    () =>
      listControlPlaneDecisions({
        goal_id: activeGoalId,
        work_item_id: activeWorkItemId,
        run_id: activeRunId,
        limit: 50,
      }),
  );

  const artifactsQuery = useSWR<ControlPlaneArtifactListResponse>(
    activeGoalId || activeWorkItemId
      ? [
          "control-plane-artifacts",
          activeGoalId,
          activeWorkItemId,
          activeRunId,
        ]
      : null,
    () =>
      listControlPlaneArtifacts({
        goal_id: activeGoalId,
        work_item_id: activeWorkItemId,
        run_id: activeRunId,
        limit: 50,
      }),
  );

  const approvalsQuery = useSWR<ControlPlaneApprovalListResponse>(
    activeWorkItemId
      ? approvedWork
        ? ["control-plane-approvals", selectedWorkItem?.company_id, activeWorkItemId, APPROVAL_HISTORY_LIMIT]
        : ["control-plane-approvals", selectedWorkItem?.company_id, activeWorkItemId]
      : null,
    () => listControlPlaneApprovals({
      company_id: selectedWorkItem?.company_id,
      work_item_id: activeWorkItemId,
      limit: approvedWork ? APPROVAL_HISTORY_LIMIT : 50,
    }),
  );
  const approvalPage = approvalsQuery.data;
  const completeApprovalHistory = approvalPage && (
    approvalPage.next_cursor === null ||
    (approvalPage.next_cursor === undefined && approvalPage.approvals.length < APPROVAL_HISTORY_LIMIT)
  );
  const selectedRequest = selectedWorkItem && workRequests.get(workRequestScope(selectedWorkItem));
  const unconfirmedKey = approvedWork && selectedWorkItem && selectedRequest?.unconfirmed &&
    selectedRequest.approvalId === approvedWork.approvalId && matchesWorkRequest(selectedRequest, selectedWorkItem)
    ? selectedRequest.body.idempotency_key
    : undefined;
  const linkedApprovalKey = approvedWork && selectedWorkItem && completeApprovalHistory &&
    !goalsQuery.error && !goalsQuery.isValidating && !workItemsQuery.error && !workItemsQuery.isValidating &&
    !approvalsQuery.error && !approvalsQuery.isValidating
    ? selectWorkItemExecutionReview(selectedWorkItem, approvalPage.approvals, approvedWork, unconfirmedKey).approvedExecutionKey
    : undefined;
  const unconfirmedWorkRequest = selectedWorkItem && selectedRequest?.unconfirmed &&
    (!approvedWork || linkedApprovalKey) && matchesWorkRequest(
    selectedRequest,
    selectedWorkItem,
    approvedWork ? linkedApprovalKey
      : selectWorkItemExecutionReview(selectedWorkItem, approvalsQuery.data?.approvals ?? []).approvedExecutionKey,
  ) ? selectedRequest.command : undefined;

  const budgetUsageQuery = useSWR<ControlPlaneBudgetUsageListResponse>(
    activeRunId ? ["control-plane-budget-usage", activeRunId] : null,
    () =>
      listControlPlaneBudgetUsage({ run_id: activeRunId, limit: BUDGET_USAGE_LIMIT }),
    { keepPreviousData: false },
  );
  const budgetUsage =
    activeRunId && !budgetUsageQuery.isLoading && !budgetUsageQuery.error
      ? budgetUsageQuery.data
      : undefined;

  const timelineQuery = useSWR<ControlPlaneTimelineResponse>(
    activeRunId ? ["control-plane-timeline", activeRunId] : null,
    () => getControlPlaneTimeline({ run_id: activeRunId, limit: 100 }),
  );

  const { mutate: mutateCache } = useSWRConfig();
  const workActivityKey =
    showWorkActivity && selectedWorkItem?.company_id && selectedWorkItem.work_item_id
      ? (["control-plane-work-activity", selectedWorkItem.company_id, selectedWorkItem.work_item_id] as const)
      : null;
  const workActivityQuery = useSWR(
    workActivityKey,
    ([, companyId, workItemId]) => getControlPlaneWorkItemActivity(workItemId, companyId),
    { keepPreviousData: false, shouldRetryOnError: false },
  );
  const workActivity = workActivityKey && !workActivityQuery.error ? workActivityQuery.data : undefined;
  const refreshWorkActivity = workActivityQuery.mutate;

  const evolutionProposalsQuery =
    useSWR<ControlPlaneEvolutionProposalListResponse>(
      ["control-plane-evolution-proposals", { limit: 25 }],
      () => listControlPlaneEvolutionProposals({ limit: 25 }),
    );

  const budgetPoliciesQuery = useSWR<ControlPlaneBudgetPolicyListResponse>(
    ["control-plane-budget-policies", { limit: 25 }],
    () => listControlPlaneBudgetPolicies({ limit: 25 }),
  );

  const pinActiveGoal = useCallback(() => {
    if (!activeGoalId) return;
    selectionRevision.current += 1;
    setSelectedGoalId((goalId) => goalId ?? activeGoalId);
  }, [activeGoalId]);

  const selectGoal = useCallback((goalId: string) => {
    selectionRevision.current += 1;
    setSelectedGoalId(goalId);
    setSelectedWorkItemId(undefined);
    setSelectedRunId(undefined);
  }, []);

  const selectWorkItem = useCallback((workItemId: string) => {
    selectionRevision.current += 1;
    setSelectedWorkItemId(workItemId);
    setSelectedRunId(undefined);
  }, []);

  const refreshAll = useCallback(async () => {
    await Promise.all([
      goalsQuery.mutate(),
      workItemsQuery.mutate(),
      runsQuery.mutate(),
      decisionsQuery.mutate(),
      artifactsQuery.mutate(),
      approvalsQuery.mutate(),
      budgetUsageQuery.mutate(),
      timelineQuery.mutate(),
      refreshWorkActivity(),
      evolutionProposalsQuery.mutate(),
      budgetPoliciesQuery.mutate(),
    ]);
  }, [
    approvalsQuery,
    artifactsQuery,
    budgetPoliciesQuery,
    budgetUsageQuery,
    decisionsQuery,
    evolutionProposalsQuery,
    goalsQuery,
    refreshWorkActivity,
    runsQuery,
    timelineQuery,
    workItemsQuery,
  ]);

  const refresh = useCallback(() => {
    void refreshAll().then(
      () => setRefreshError(undefined),
      (error: unknown) => setRefreshError(() => error),
    );
  }, [refreshAll]);

  const refreshApprovals = approvalsQuery.mutate;
  const refreshWorkItems = workItemsQuery.mutate;
  const approveApproval = useCallback(
    async (approvalId: string, reviewedIntentHash?: string) => {
      const approval = approvalsQuery.data?.approvals.find((record) => record.approval_id === approvalId);
      setApprovalActionId(approvalId);
      try {
        await resolveApproval(approvalId, "approve", reviewedIntentHash).catch(async (error: unknown) => {
          if (approval?.company_id && approval.work_item_id && isWorkItemApprovalOwnerConflict(approval, error)) {
            const { company_id, work_item_id } = approval;
            await Promise.allSettled([
              refreshWorkItems(),
              approvedWork ? refreshApprovals() : mutateCache(
                ["control-plane-approvals", company_id, work_item_id],
                listControlPlaneApprovals({ company_id, work_item_id, limit: 50 }),
                { revalidate: false },
              ),
              mutateCache(
                ["control-plane-work-activity", company_id, work_item_id],
                getControlPlaneWorkItemActivity(work_item_id, company_id),
                { revalidate: false },
              ),
            ]);
          } else if (reviewedIntentHash !== undefined) {
            await Promise.allSettled([refreshApprovals(), refreshWorkActivity()]);
          }
          throw error;
        });
        await refreshAll();
      } finally {
        setApprovalActionId(undefined);
      }
    },
    [
      approvedWork,
      approvalsQuery.data?.approvals,
      mutateCache,
      refreshAll,
      refreshApprovals,
      refreshWorkActivity,
      refreshWorkItems,
    ],
  );

  const rejectApproval = useCallback(
    async (approvalId: string) => {
      setApprovalActionId(approvalId);
      try {
        await resolveApproval(approvalId, "reject");
        await refreshAll();
      } finally {
        setApprovalActionId(undefined);
      }
    },
    [refreshAll],
  );

  const createGoal = useCallback(
    async (payload: ControlPlaneGoalCreateRequest) => {
      const revision = selectionRevision.current;
      setGoalActionId("create");
      try {
        const goal = await createControlPlaneGoal({
          status: "active",
          created_by: "human:operator",
          ...payload,
        });
        const goalId = confirmCreation(goal, goal?.goal_id, payload, defaultCompanyId);
        if ("work_item_id" in goal) throw new Error(CREATION_UNCONFIRMED);
        if (revision === selectionRevision.current) selectGoal(goalId);
        refresh();
      } finally {
        setGoalActionId(undefined);
      }
    },
    [defaultCompanyId, refresh, selectGoal],
  );

  const createWorkItem = useCallback(
    async (payload: ControlPlaneWorkItemCreateRequest) => {
      const goalId = (payload.goal_id ?? activeGoalId)?.trim() || undefined;
      const goalCompanyId = goals.find((goal) => goal.goal_id === goalId)?.company_id;
      // Reordering the goal list must not change the open work creation scope.
      if (goalId === activeGoalId) pinActiveGoal();
      const revision = selectionRevision.current;
      setWorkItemActionId("create");
      try {
        const workItem = await createControlPlaneWorkItem({
          status: "ready",
          priority: "medium",
          source: "manual",
          created_by: "human:operator",
          ...payload,
          goal_id: goalId,
        });
        const workItemId = confirmCreation(workItem, workItem?.work_item_id, payload, defaultCompanyId);
        if (workItem.goal_id !== (goalId ?? null) ||
            (goalCompanyId !== undefined && workItem.company_id !== goalCompanyId) ||
            (payload.approval_required === true && workItem.approval_required !== true)) {
          throw new Error(CREATION_UNCONFIRMED);
        }
        if (revision === selectionRevision.current && goalId === activeGoalId) {
          selectWorkItem(workItemId);
        }
        refresh();
      } finally {
        setWorkItemActionId(undefined);
      }
    },
    [activeGoalId, defaultCompanyId, goals, pinActiveGoal, refresh, selectWorkItem],
  );

  const updateWorkItemStatus = useCallback(
    async (
      workItemId: string,
      payload: ControlPlaneWorkItemStatusUpdateRequest,
    ) => {
      setWorkItemActionId(workItemId);
      try {
        const workItem = await updateControlPlaneWorkItemStatus(workItemId, {
          actor_id: "human:operator",
          ...payload,
        });
        discardChangedWorkRequest(workItem, workItemId, payload.company_id);
        setSelectedWorkItemId(workItem.work_item_id);
        setSelectedRunId(undefined);
        await refreshAll();
      } finally {
        setWorkItemActionId(undefined);
      }
    },
    [discardChangedWorkRequest, refreshAll],
  );

  const withWorkItemAction = useCallback(async <T,>(
    id: string, action: () => Promise<T>, showError = () => true,
  ) => {
    setWorkItemActions((actions) =>
      new Map(actions).set(id, { pending: (actions.get(id)?.pending ?? 0) + 1 }),
    );
    let errorMessage: string | undefined;
    try {
      const result = await action();
      await refreshAll();
      return result;
    } catch (error) {
      if (showError()) errorMessage = error instanceof Error ? error.message : String(error);
      if (requiresWorkItemReview(error)) {
        await Promise.allSettled([refreshWorkItems(), refreshApprovals(), refreshWorkActivity()]);
      }
      throw error;
    } finally {
      setWorkItemActions((actions) => {
        const previous = actions.get(id);
        if (!previous) return actions;

        const pending = previous.pending - 1;
        const error = errorMessage ?? previous.error;
        const next = new Map(actions);
        if (pending > 0 || error !== undefined) {
          next.set(id, { pending, error });
        } else {
          next.delete(id);
        }
        return next;
      });
    }
  }, [refreshAll, refreshApprovals, refreshWorkActivity, refreshWorkItems]);

  const executeWorkItem = useCallback((
    command: WorkRequestCommand, id: string, payload: ControlPlaneWorkItemRunRequest, approvedKey?: string,
  ) => {
    const send = command === "run" ? runControlPlaneWorkItem : retryControlPlaneWorkItem;
    const workItem = workItems.find((item) => item.work_item_id === id && item.company_id === payload.company_id);
    if (approvedWork && (
      command !== "run" || !linkedApprovalKey || id !== approvedWork.workItemId ||
      !workItem || !payload.actor_id ||
      (approvedKey !== undefined && approvedKey !== linkedApprovalKey) ||
      payload.idempotency_key !== undefined || payload.agent_id !== undefined ||
      payload.input !== undefined || payload.trace_id !== undefined
    )) {
      return Promise.reject(APPROVED_WORK_UNAVAILABLE);
    }
    const executionKey = approvedWork ? linkedApprovalKey : approvedKey;
    if (!workItem || !payload.actor_id || payload.idempotency_key !== undefined ||
        payload.agent_id !== undefined || payload.input !== undefined || payload.trace_id !== undefined) {
      return withWorkItemAction(id, () => send(id, withIdempotencyKey(payload, executionKey)));
    }

    const scope = workRequestScope(workItem);
    const existing = currentWorkRequests.current.get(scope);
    const compatibleKey = executionKey ?? selectWorkItemExecutionReview(
      workItem, approvalsQuery.data?.approvals ?? [],
    ).approvedExecutionKey;
    const canReplay = existing && existing.command === command && existing.body.actor_id === payload.actor_id &&
      matchesWorkRequest(existing, workItem, compatibleKey);
    if (unconfirmedKey && (!canReplay || existing.approvalId !== approvedWork?.approvalId)) {
      return Promise.reject(APPROVED_WORK_UNAVAILABLE);
    }
    if (canReplay && existing.pending) return existing.pending;
    const entry: WorkRequest = canReplay ? existing : {
      command, workItem, approvalId: approvedWork?.approvalId,
      body: withIdempotencyKey(payload, executionKey), unconfirmed: false,
    };

    let showError = true;
    const pending = withWorkItemAction(id, async () => {
      try {
        const receipt = await Promise.resolve().then(() => send(id, entry.body));
        if (receipt?.work_item?.company_id !== workItem.company_id ||
            receipt.work_item.work_item_id !== id ||
            typeof receipt.run?.run_id !== "string" || !receipt.run.run_id.trim()) {
          throw new ApiClientError(200, "Invalid work execution response");
        }
        if (currentWorkRequests.current.get(scope)?.body === entry.body) recordWorkRequest(scope);
        return receipt;
      } catch (error) {
        const current = currentWorkRequests.current.get(scope);
        const unconfirmed = isWorkRequestUnconfirmed(error, current?.body === entry.body && current.unconfirmed);
        showError = current?.body === entry.body;
        if (current?.body === entry.body) {
          recordWorkRequest(scope, unconfirmed ? { ...entry, pending: undefined, unconfirmed } : undefined);
        }
        if (unconfirmed || isWorkExecutionFailure(error)) await Promise.allSettled([refreshAll()]);
        if (unconfirmed) showError = currentWorkRequests.current.get(scope)?.body === entry.body;
        throw error;
      }
    }, () => showError);
    recordWorkRequest(scope, { ...entry, pending });
    return pending;
  }, [approvedWork, approvalsQuery.data?.approvals, linkedApprovalKey, recordWorkRequest, refreshAll, unconfirmedKey, withWorkItemAction, workItems]);
  const runWorkItem = useCallback((id: string, payload: ControlPlaneWorkItemRunRequest, approvedKey?: string) =>
    executeWorkItem("run", id, payload, approvedKey), [executeWorkItem]);
  const retryWorkItem = useCallback((id: string, payload: ControlPlaneWorkItemRunRequest) =>
    executeWorkItem("retry", id, payload), [executeWorkItem]);
  const reassignWorkItem = useCallback((id: string, payload: ControlPlaneWorkItemReassignRequest) =>
    withWorkItemAction(id, async () => {
      const workItem = await reassignControlPlaneWorkItem(id, payload);
      discardChangedWorkRequest(workItem, id, payload.company_id);
      return workItem;
    }, () => false), [discardChangedWorkRequest, withWorkItemAction]);
  const blockWorkItem = useCallback((id: string, payload: ControlPlaneWorkItemBlockRequest) =>
    withWorkItemAction(id, () => blockControlPlaneWorkItem(id, payload)), [withWorkItemAction]);
  const closeWorkItem = useCallback((id: string, payload: ControlPlaneWorkItemCloseRequest) =>
    withWorkItemAction(id, () => closeControlPlaneWorkItem(id, payload)), [withWorkItemAction]);
  const acceptWorkItemArtifact = useCallback((id: string, payload: ControlPlaneWorkItemAcceptRequest) =>
    withWorkItemAction(id, async () => {
      const companyId = payload.company_id ?? workItems.find((item) => item.work_item_id === id)?.company_id;
      const key = JSON.stringify([companyId, id]);
      const pendingReview = { receipt: null };
      setWorkItemReviews((reviews) => new Map(reviews).set(key, pendingReview));

      const response = await acceptControlPlaneWorkItemArtifact(id, payload);
      const work = response?.work_item;
      const acceptance = response?.acceptance;
      const acceptanceId = acceptance?.acceptance_id;
      const artifactId = acceptance?.artifact_id;
      if (
        payload.verdict !== "accepted" || acceptance?.verdict !== payload.verdict ||
        work?.work_item_id !== id || work.company_id !== companyId ||
        typeof acceptanceId !== "string" || !/^\S{1,48}$/.test(acceptanceId) ||
        typeof artifactId !== "string" || !artifactId.trim() || artifactId !== payload.artifact_id ||
        work.metadata?.acceptance_id !== acceptanceId || work.metadata?.accepted_artifact_id !== artifactId
      ) return;

      setWorkItemReviews((reviews) => reviews.get(key) === pendingReview
        ? new Map(reviews).set(key, { receipt: { acceptanceId, artifactId } })
        : reviews);
    }), [withWorkItemAction, workItems]);

  const createBudgetPolicy = useCallback(
    async (payload: ControlPlaneBudgetPolicyCreateRequest) => {
      setBudgetPolicyActionId("create");
      try {
        await createControlPlaneBudgetPolicy({
          status: "active",
          warning_threshold: 0.8,
          created_by: "human:operator",
          ...payload,
        });
        await refreshAll();
      } finally {
        setBudgetPolicyActionId(undefined);
      }
    },
    [refreshAll],
  );

  const updateBudgetPolicy = useCallback(
    async (
      budgetId: string,
      payload: ControlPlaneBudgetPolicyUpdateRequest,
    ) => {
      setBudgetPolicyActionId(budgetId);
      try {
        await updateControlPlaneBudgetPolicy(budgetId, {
          actor_id: "human:operator",
          ...payload,
        });
        await refreshAll();
      } finally {
        setBudgetPolicyActionId(undefined);
      }
    },
    [refreshAll],
  );

  const summary = summarizeControlPlaneWorkbench({
    goals: goalsQuery.data,
    workItems: workItemsQuery.data,
    approvals: approvalsQuery.data,
    budgetUsage,
  });

  return {
    goals,
    workItems,
    workItemStatusTransitions: workItemsQuery.data?.status_transitions,
    runs,
    decisions: decisionsQuery.data?.decisions ?? [],
    artifacts: artifactsQuery.data?.artifacts ?? [],
    budgetPolicies: budgetPoliciesQuery.data?.budget_policies ?? [],
    evolutionProposals:
      evolutionProposalsQuery.data?.evolution_proposals ?? [],
    approvals: approvalsQuery.data?.approvals ?? [],
    budgetUsage: budgetUsage?.usage ?? [],
    timeline: timelineQuery.data?.timeline ?? [],
    workActivity: workActivity?.activity ?? [],
    workActivityCost: workActivity?.cost_summary,
    isWorkActivityLoading: Boolean(workActivityKey && workActivityQuery.isLoading),
    workActivityError: Boolean(workActivityKey && workActivityQuery.error),
    selectedGoal,
    selectedWorkItem,
    approvedWork,
    approvedWorkCanRun: approvedWork ? Boolean(linkedApprovalKey) : undefined,
    reviewedAcceptance,
    activeRun,
    activeGoalId,
    activeWorkItemId,
    activeRunId,
    selectedRunId,
    pinActiveGoal,
    selectGoal,
    selectWorkItem,
    selectRun: setSelectedRunId,
    approveApproval,
    rejectApproval,
    createGoal,
    createWorkItem,
    updateWorkItemStatus,
    runWorkItem,
    retryWorkItem,
    unconfirmedWorkRequest,
    reassignWorkItem,
    blockWorkItem,
    closeWorkItem,
    acceptWorkItemArtifact,
    workItemError: activeWorkItemAction?.error,
    workItemAction: activeWorkItemAction?.pending ? activeWorkItemId : undefined,
    createBudgetPolicy,
    updateBudgetPolicy,
    refresh,
    summary,
    approvalActionId,
    goalActionId,
    workItemActionId,
    budgetPolicyActionId,
    isLoading: goalsQuery.isLoading || workItemsQuery.isLoading,
    isEvidenceLoading:
      runsQuery.isLoading ||
      decisionsQuery.isLoading ||
      artifactsQuery.isLoading ||
      approvalsQuery.isLoading ||
      budgetUsageQuery.isLoading ||
      timelineQuery.isLoading,
    isBudgetPolicyLoading: budgetPoliciesQuery.isLoading,
    isEvolutionLoading: evolutionProposalsQuery.isLoading,
    error:
      goalsQuery.error ||
      workItemsQuery.error ||
      runsQuery.error ||
      decisionsQuery.error ||
      artifactsQuery.error ||
      approvalsQuery.error ||
      budgetPoliciesQuery.error ||
      budgetUsageQuery.error ||
      timelineQuery.error ||
      evolutionProposalsQuery.error ||
      refreshError,
  };
}

export type ControlPlaneWorkbenchState = ReturnType<
  typeof useControlPlaneWorkbench
>;
