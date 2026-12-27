"use client";

import { useLocale, useTranslations } from "next-intl";
import type { ReactNode } from "react";
import { useControlPlaneOperatingMetrics, type ControlPlaneAgentRun } from "@/entities/control-plane";
import { ExecutionRecoveryPanel } from "@/features/execution-controls";
import { Skeleton } from "@/shared/ui/skeleton";
import { formatCost } from "./format-cost";

function formatNumber(value: number | null | undefined, locale: string, unknown: string, fractionDigits = 1): string {
  if (value == null || !Number.isFinite(value)) return unknown;
  return new Intl.NumberFormat(locale, { maximumFractionDigits: fractionDigits }).format(value);
}

function formatAcceptanceRate(attempted: number, rate: number | null, locale: string, unknown: string): string {
  if (!Number.isFinite(attempted) || attempted <= 0) return unknown;
  if (rate == null || !Number.isFinite(rate) || rate < 0 || rate > 1) return unknown;
  if (rate === 0) return "0%";
  if (rate < 0.001) return `<${formatNumber(0.1, locale, unknown)}%`;
  if (rate > 0.999 && rate < 1) return `>${formatNumber(99.9, locale, unknown)}%`;
  return `${formatNumber(rate * 100, locale, unknown)}%`;
}

function formatAmount(value: number | null | undefined, locale: string, unknown: string): string {
  if (value == null || !Number.isFinite(value)) return unknown;
  return formatCost(value, locale);
}

function formatAge(value: number | null, locale: string, unknown: string, secondsUnit: string): string {
  if (value == null || !Number.isFinite(value)) return unknown;
  return `${formatNumber(value, locale, unknown)} ${secondsUnit}`;
}

function Metric({ label, value, detail }: { label: string; value: string; detail?: ReactNode }) {
  return (
    <div className="min-w-0 rounded-lg border bg-background/70 p-3">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="mt-1 break-words text-lg font-semibold tabular-nums">{value}</p>
      {detail && <p className="mt-1 text-xs text-muted-foreground">{detail}</p>}
    </div>
  );
}

export function OperatingMetricsPanel({ companyId, activeRun, onRefresh }: {
  companyId?: string;
  activeRun?: ControlPlaneAgentRun;
  onRefresh?: () => void;
}) {
  const t = useTranslations("operatingMetrics");
  const locale = useLocale();
  const query = useControlPlaneOperatingMetrics(companyId);
  const unknown = t("unknown");
  const secondsUnit = t("secondsUnit");
  const workItems = query.data?.work_items;
  const recoveryMetrics = !query.error && query.data && (!companyId || query.data.company_id === companyId)
    ? query.data
    : undefined;

  return (
    <section className="rounded-lg border border-white/70 bg-white/80 p-4 shadow-[0_18px_50px_rgba(15,23,42,0.08)] backdrop-blur-xl dark:border-white/10 dark:bg-zinc-950/50 dark:shadow-none" aria-label={t("title")}>
      <div className="mb-3">
        <h2 className="text-sm font-semibold">{t("title")}</h2>
        <p className="mt-1 text-xs text-muted-foreground">{t("description")}</p>
      </div>
      {query.error && <p role="alert" className="mb-3 text-sm text-destructive">{t("unavailable", { error: query.error instanceof Error ? query.error.message : String(query.error) })}</p>}
      {query.isLoading && !query.data ? <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">{Array.from({ length: 6 }, (_, index) => <Skeleton key={index} className="h-24 rounded-lg" />)}</div> : query.data ? (
        <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
          <Metric
            label={t("queueP95")}
            value={formatAge(query.data.queue_delay.p95_seconds, locale, unknown, secondsUnit)}
            detail={t("queueSample", { size: query.data.queue_delay.sample_size, sampled: query.data.queue_delay.sampled_work_items, cap: query.data.queue_delay.sample_limit, excluded: query.data.queue_delay.excluded_without_run })}
          />
          <Metric
            label={t("pendingApprovals")}
            value={formatNumber(query.data.approvals.pending, locale, unknown, 0)}
            detail={t("oldestPendingAge", { age: formatAge(query.data.approvals.oldest_pending_age_seconds, locale, unknown, secondsUnit) })}
          />
          <Metric
            label={t("runSuccess")}
            value={query.data.runs.success_rate == null ? unknown : `${formatNumber(query.data.runs.success_rate * 100, locale, unknown)}%`}
            detail={t("runCount", { count: formatNumber(query.data.runs.total, locale, unknown, 0), errors: formatNumber(query.data.runs.adapter_errors, locale, unknown, 0) })}
          />
          <Metric
            label={t("acceptedOutcomes")}
            value={formatNumber(query.data.costs.accepted_outcome_count, locale, unknown, 0)}
            detail={(
              <>
                <span className="block wrap-anywhere">
                  {t("allAttemptCost", { cost: formatAmount(query.data.costs.full_cost_usd_total, locale, unknown) })}
                </span>
                <span className="mt-1 block wrap-anywhere">
                  {t("estimatedCharges", {
                    amount: formatAmount(query.data.costs.charged_ceiling_usd_total, locale, unknown),
                    count: formatNumber(query.data.costs.charged_ceiling_charge_count, locale, unknown, 0),
                  })}
                </span>
              </>
            )}
          />
          <Metric
            label={t("unmeteredCoverage")}
            value={t("unmeteredOfRuns", { unmetered: formatNumber(query.data.costs.unmetered_run_count, locale, unknown, 0), total: formatNumber(query.data.runs.total, locale, unknown, 0) })}
            detail={t("meteredSources", { usage: formatNumber(query.data.costs.budget_usage_run_coverage, locale, unknown, 0), reported: formatNumber(query.data.costs.run_cost_coverage, locale, unknown, 0) })}
          />
          <Metric
            label={t("unresolvedLeases")}
            value={formatNumber(query.data.unresolved_execution_leases.count, locale, unknown, 0)}
            detail={t("oldestLeaseAge", { age: formatAge(query.data.unresolved_execution_leases.oldest_age_seconds, locale, unknown, secondsUnit) })}
          />
          <Metric
            label={t("pendingOutbox")}
            value={formatNumber(query.data.pending_outbox.count, locale, unknown, 0)}
            detail={t("oldestOutboxAge", { age: formatAge(query.data.pending_outbox.oldest_age_seconds, locale, unknown, secondsUnit) })}
          />
          {workItems && (
            <Metric
              label={t("goalAcceptance")}
              value={formatAcceptanceRate(workItems.attempted, workItems.acceptance_rate, locale, unknown)}
              detail={(
                <>
                  <span className="block wrap-anywhere">
                    {t("attemptedWork", {
                      accepted: formatNumber(workItems.accepted, locale, unknown, 0),
                      attempted: formatNumber(workItems.attempted, locale, unknown, 0),
                    })}
                  </span>
                  <span className="mt-1 block wrap-anywhere">
                    {t("failedAndRejected", {
                      failed: formatNumber(workItems.failed, locale, unknown, 0),
                      rejected: formatNumber(workItems.rejected, locale, unknown, 0),
                    })}
                  </span>
                  <span className="mt-1 block wrap-anywhere">
                    {t("cancelledAndBlocked", {
                      cancelled: formatNumber(workItems.cancelled, locale, unknown, 0),
                      blocked: formatNumber(workItems.approval_blocked, locale, unknown, 0),
                    })}
                  </span>
                </>
              )}
            />
          )}
        </div>
      ) : !query.error ? <p className="text-sm text-muted-foreground">{t("unknown")}</p> : null}
      {recoveryMetrics && (
        <ExecutionRecoveryPanel
          companyId={recoveryMetrics.company_id}
          unresolvedCount={recoveryMetrics.unresolved_execution_leases.count}
          activeRun={activeRun}
          onRefresh={() => {
            void query.mutate();
            onRefresh?.();
          }}
        />
      )}
    </section>
  );
}
