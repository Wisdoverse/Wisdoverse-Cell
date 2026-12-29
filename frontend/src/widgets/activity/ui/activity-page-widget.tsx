"use client";

import { useMemo, useState } from "react";
import { Activity, AlertTriangle, CheckCircle2, Timer } from "lucide-react";
import { useTranslations } from "next-intl";
import useSWR from "swr";

import {
  ActivityFiltersBar,
  type ActivityFilters,
} from "./activity-filters";
import { ActivityTimeline } from "./activity-timeline";
import { MetricSummary, type MetricSummaryItem } from "@/shared/ui/metric-summary";
import { PageHeader } from "@/shared/ui/page-header";
import { controlPlaneRunsToActivityEvents } from "@/entities/activity";
import {
  listControlPlaneRuns,
  type AgentRunStatus,
  type ControlPlaneAgentRun,
} from "@/entities/control-plane";
import { AGENT_REGISTRY } from "@/entities/agent";

type ActivitySummaryKey = "total" | "running" | "attention" | "completed";

const attentionStatuses = new Set<AgentRunStatus>([
  "failed",
  "cancelled",
  "timed_out",
]);

function summarizeRuns(
  runs: ControlPlaneAgentRun[],
): MetricSummaryItem<ActivitySummaryKey>[] {
  let running = 0;
  let attention = 0;
  let completed = 0;

  for (const run of runs) {
    if (run.status === "running" || run.status === "pending") running += 1;
    if (attentionStatuses.has(run.status)) attention += 1;
    if (run.status === "succeeded") completed += 1;
  }

  return [
    { key: "total", value: runs.length, icon: Activity, tone: "slate" },
    { key: "running", value: running, icon: Timer, tone: "sky" },
    { key: "attention", value: attention, icon: AlertTriangle, tone: "amber" },
    { key: "completed", value: completed, icon: CheckCircle2, tone: "emerald" },
  ];
}

export function ActivityPageWidget() {
  const t = useTranslations("activity");
  const [filters, setFilters] = useState<ActivityFilters>({});
  const { data, error, isLoading } = useSWR(["activity-control-plane-runs"], () =>
    listControlPlaneRuns({ limit: 100 }),
  );

  const runs = useMemo(() => data?.runs ?? [], [data?.runs]);
  const events = useMemo(
    () =>
      controlPlaneRunsToActivityEvents(runs, (run) =>
        t("runEvent", {
          runId: run.run_id,
          status: t(`runStatuses.${run.status}`),
        }),
      ),
    [runs, t],
  );
  const filteredEvents = useMemo(
    () =>
      filters.domain
        ? events.filter((event) => {
            const agentMeta = AGENT_REGISTRY[event.agent_id];
            return agentMeta?.domain === filters.domain;
          })
        : events,
    [events, filters.domain],
  );
  const summary = useMemo(() => summarizeRuns(runs), [runs]);

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={
          <ActivityFiltersBar filters={filters} onFiltersChange={setFilters} />
        }
      />
      {!isLoading && !error ? (
        <MetricSummary
          ariaLabel={t("summaryAriaLabel")}
          columns={4}
          metrics={summary}
          getText={(key, field) => t(`summary.${key}.${field}`)}
        />
      ) : null}
      {isLoading ? (
        <p className="text-sm text-muted-foreground">{t("loading")}</p>
      ) : error ? (
        <p className="text-sm text-destructive">{t("loadError")}</p>
      ) : (
        <ActivityTimeline events={filteredEvents} />
      )}
    </div>
  );
}
