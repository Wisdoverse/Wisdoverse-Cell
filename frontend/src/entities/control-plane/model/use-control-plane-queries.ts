import useSWR from "swr";

import {
  getControlPlaneGoal,
  listControlPlaneGoals,
  getControlPlaneOperatingMetrics,
  getControlPlaneWorkItem,
  listControlPlaneRuns,
  listControlPlaneWorkItems,
  listUnresolvedExecutions,
  type ControlPlaneGoalFilters,
  type ControlPlaneRunFilters,
  type ControlPlaneWorkItemFilters,
} from "../api/control-plane";
import type {
  ControlPlaneGoalListResponse,
  ControlPlaneOperatingMetrics,
  ControlPlaneRunListResponse,
  ControlPlaneWorkItemListResponse,
} from "./types";

export function useControlPlaneGoals(filters?: ControlPlaneGoalFilters, includeGoalId?: string) {
  return useSWR<ControlPlaneGoalListResponse>(
    includeGoalId ? ["control-plane-goals", filters, includeGoalId] : ["control-plane-goals", filters],
    async () => {
      const page = await listControlPlaneGoals(filters);
      if (!includeGoalId) return page;
      const companyId = page.goals[0]?.company_id;
      const matches = page.goals.filter((goal) => goal.goal_id === includeGoalId);
      if (!companyId?.trim() || matches.length > 1) {
        throw new Error("Goal response does not match the requested goal");
      }
      const goal = matches[0] ?? await getControlPlaneGoal(includeGoalId);
      if (goal?.goal_id !== includeGoalId || goal.company_id !== companyId) {
        throw new Error("Goal response does not match the requested goal");
      }
      const goals = page.goals.filter((item) => item.company_id === companyId);
      return { ...page, goals: matches.length ? goals : [...goals, goal] };
    },
    includeGoalId ? { keepPreviousData: false, shouldRetryOnError: false } : undefined,
  );
}

export function useControlPlaneOperatingMetrics(companyId?: string) {
  return useSWR<ControlPlaneOperatingMetrics>(
    ["control-plane-operating-metrics", companyId],
    () => getControlPlaneOperatingMetrics(companyId),
    { refreshInterval: 30_000 },
  );
}

export function useControlPlaneWorkItems(
  filters?: ControlPlaneWorkItemFilters,
  include?: { workItemId: string; companyId?: string },
) {
  return useSWR<ControlPlaneWorkItemListResponse>(
    !include ? ["control-plane-work-items", filters]
      : include.companyId ? ["control-plane-work-items", filters, include] : null,
    async () => {
      const page = await listControlPlaneWorkItems(filters);
      if (!include) return page;
      const { companyId, workItemId } = include;
      const goalId = filters?.goal_id;
      const matches = page.work_items.filter((item) => item.work_item_id === workItemId);
      if (!companyId || !goalId || matches.length > 1) {
        throw new Error("Work item response does not match the requested work item");
      }
      const item = matches[0] ?? await getControlPlaneWorkItem(workItemId);
      if (item?.work_item_id !== workItemId || item.company_id !== companyId || item.goal_id !== goalId) {
        throw new Error("Work item response does not match the requested work item");
      }
      const work_items = page.work_items.filter((row) => row.company_id === companyId && row.goal_id === goalId);
      return { ...page, work_items: matches.length ? work_items : [...work_items, item] };
    },
    include ? { keepPreviousData: false, shouldRetryOnError: false } : undefined,
  );
}

export function useControlPlaneRuns(filters?: ControlPlaneRunFilters) {
  const shouldFetch = Boolean(
    filters?.goal_id || filters?.work_item_id || filters?.agent_id || filters?.trace_id,
  );
  return useSWR<ControlPlaneRunListResponse>(
    shouldFetch ? ["control-plane-runs", filters] : null,
    () => listControlPlaneRuns(filters),
  );
}

export function useUnresolvedExecutions(companyId?: string, cursor?: string) {
  return useSWR(
    companyId ? (["control-plane-unresolved-executions", companyId, cursor] as const) : null,
    ([, company, pageCursor]) => listUnresolvedExecutions(company, pageCursor),
    { keepPreviousData: false, refreshInterval: 30_000, shouldRetryOnError: false },
  );
}
