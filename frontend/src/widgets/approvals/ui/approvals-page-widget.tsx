"use client";

import { useCallback, useMemo, useRef, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { toast } from "sonner";
import useSWR, { SWRConfig } from "swr";
import { AlertTriangle, Clock3, ShieldCheck } from "lucide-react";
import type { LucideIcon } from "lucide-react";

import { ApprovalFilters } from "./approval-filters";
import { ApprovalList, type ApprovalListItem } from "./approval-list";
import { Button } from "@/shared/ui/button";
import { PageHeader } from "@/shared/ui/page-header";
import {
  isPendingExecutionApproval,
  isPendingWorkItemApproval,
  listControlPlaneApprovals,
  readApprovedWork,
  readNativeWbsReview,
  readScheduledWakeupReview,
  type ApprovedWork,
  type ControlPlaneApproval,
} from "@/entities/control-plane";
import { isWorkItemApprovalOwnerConflict, resolveApproval } from "@/features/control-plane-operations";
import type { ApprovalRequest } from "@/lib/api/types";

function approvalUrgency(
  approval: ControlPlaneApproval,
): ApprovalRequest["urgency"] {
  const urgency = approval.metadata.urgency;
  if (urgency === "urgent" || urgency === "normal" || urgency === "low") {
    return urgency;
  }
  return "normal";
}

function toApprovalListItem(approval: ControlPlaneApproval): ApprovalListItem {
  const nativeReview = readNativeWbsReview(approval);
  const wakeupReview = nativeReview === undefined ? readScheduledWakeupReview(approval) : undefined;
  return {
    id: approval.approval_id,
    source_agent_id: approval.source_agent_id,
    requested_by: approval.requested_by,
    approval_type: approval.category,
    title: approval.proposed_action,
    summary: approval.reason || approval.risk,
    risk: approval.risk,
    rollback_note: approval.rollback_note,
    affected_resources: approval.affected_resources,
    context_link: nativeReview === undefined && wakeupReview === undefined && !isPendingExecutionApproval(approval)
      ? approval.artifact_links[0] : undefined,
    urgency: approvalUrgency(approval),
    status: "pending",
    created_at: approval.created_at,
    resolved_at: approval.resolved_at ?? undefined,
    resolved_by: approval.resolved_by ?? undefined,
    record: approval,
    nativeReview,
    wakeupReview,
  };
}

function SummaryTile({
  label,
  value,
  icon: Icon,
  tone,
}: {
  label: string;
  value: number;
  icon: LucideIcon;
  tone: "amber" | "rose" | "emerald";
}) {
  const toneClass = {
    amber: "text-amber-600 dark:text-amber-300",
    rose: "text-rose-600 dark:text-rose-300",
    emerald: "text-emerald-600 dark:text-emerald-300",
  }[tone];

  return (
    <div className="rounded-lg border bg-card p-4">
      <div className="flex items-center justify-between gap-3">
        <div>
          <div className="text-2xl font-semibold leading-none tabular-nums">{value}</div>
          <div className="text-muted-foreground mt-2 text-sm">{label}</div>
        </div>
        <Icon className={toneClass} />
      </div>
    </div>
  );
}

export function ApprovalsPageWidget() {
  const [activeType, setActiveType] = useState<string>();
  const [cursor, setCursor] = useState<string>();

  return (
    <SWRConfig key={cursor ?? ""} value={{ provider: () => new Map() }}>
      <ApprovalInboxPage
        cursor={cursor}
        activeType={activeType}
        onPageChange={setCursor}
        onTypeChange={setActiveType}
      />
    </SWRConfig>
  );
}

function ApprovalInboxPage({
  cursor,
  activeType,
  onPageChange,
  onTypeChange,
}: {
  cursor: string | undefined;
  activeType: string | undefined;
  onPageChange: (cursor: string | undefined) => void;
  onTypeChange: (type: string | undefined) => void;
}) {
  const t = useTranslations("approvals");
  const tc = useTranslations("common");
  const locale = useLocale();
  const [approvedWork, setApprovedWork] = useState<ApprovedWork[]>([]);
  const inboxRef = useRef<HTMLDivElement>(null);
  const [actionIds, setActionIds] = useState<ReadonlySet<string>>(() => new Set());
  const { data, error, isLoading, mutate } = useSWR(
    "approval-inbox",
    () => listControlPlaneApprovals({ status: "pending", limit: 200, cursor }),
    { refreshInterval: 15000, dedupingInterval: 0 },
  );
  const page = error || isLoading ? undefined : data;
  const nextCursor = page?.next_cursor;
  const olderCursor = typeof nextCursor === "string" && nextCursor.trim()
    ? nextCursor
    : undefined;
  const hasPagination = Boolean(cursor || olderCursor);
  const approvals = useMemo(
    () => (page?.approvals ?? []).map(toApprovalListItem),
    [page?.approvals],
  );

  const filtered = useMemo(
    () =>
      activeType
        ? approvals.filter((approval) => approval.approval_type === activeType)
        : approvals,
    [activeType, approvals],
  );

  const counts = useMemo(() => {
    const nextCounts: Record<string, number> = { all: approvals.length };
    for (const approval of approvals) {
      nextCounts[approval.approval_type] =
        (nextCounts[approval.approval_type] ?? 0) + 1;
    }
    return nextCounts;
  }, [approvals]);
  const urgentCount = useMemo(
    () => approvals.filter((approval) => approval.urgency === "urgent").length,
    [approvals],
  );

  const handleDecision = useCallback(
    async (id: string, decision: "approve" | "reject", reviewedIntentHash?: string) => {
      if (actionIds.has(id)) return;
      setActionIds((current) => new Set(current).add(id));
      const approval = page?.approvals.find((record) => record.approval_id === id);
      try {
        try {
          const receipt = await resolveApproval(id, decision, reviewedIntentHash);
          if (decision === "approve" && approval && isPendingWorkItemApproval(approval) &&
              receipt?.approval_id === id && receipt.status === "approved" && receipt.approved === true) {
            const target = readApprovedWork(approval.goal_id, approval.work_item_id, id);
            if (target) setApprovedWork((items) => [target, ...items.filter((item) => item.approvalId !== id)]);
          }
        } finally {
          if (inboxRef.current) await mutate();
        }
        toast.success(t(decision === "approve" ? "approved" : "rejected"));
      } catch (error) {
        toast.error(decision === "approve" && isWorkItemApprovalOwnerConflict(approval, error)
          ? t("workItemOwnerChanged")
          : tc("error"));
      } finally {
        setActionIds((current) => {
          const next = new Set(current);
          next.delete(id);
          return next;
        });
      }
    },
    [actionIds, page?.approvals, mutate, t, tc],
  );

  return (
    <div ref={inboxRef} className="space-y-4">
      <PageHeader title={t("title")} description={t("description")} />
      <div role="status" className="space-y-2 empty:hidden">
        {approvedWork.map(({ goalId, workItemId, approvalId }) => {
          const query = new URLSearchParams({ goal_id: goalId, work_item_id: workItemId, approval_id: approvalId });
          return (
            <p key={approvalId} className="flex flex-wrap items-center gap-2 text-sm">
              <span id={`decision-${approvalId}`} className="break-all">{t("approved")} · {workItemId} · {approvalId}</span>
              <a className="font-medium underline" aria-describedby={`decision-${approvalId}`}
                href={`/${locale}/workflows?${query}`}>{t("viewWorkItem")}</a>
            </p>
          );
        })}
      </div>
      <div className="grid gap-3 md:grid-cols-3">
        <SummaryTile
          label={t("waitingSummary")}
          value={approvals.length}
          icon={Clock3}
          tone="amber"
        />
        <SummaryTile
          label={t("urgentSummary")}
          value={urgentCount}
          icon={AlertTriangle}
          tone="rose"
        />
        <SummaryTile
          label={t("readySummary")}
          value={filtered.length}
          icon={ShieldCheck}
          tone="emerald"
        />
      </div>
      <ApprovalFilters
        activeType={activeType}
        onTypeChange={onTypeChange}
        counts={counts}
      />
      {hasPagination && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-sm text-muted-foreground">{t("pageScope")}</p>
          <div className="flex flex-wrap gap-2">
            {cursor && (
              <Button type="button" size="sm" variant="outline" disabled={actionIds.size > 0} onClick={() => onPageChange(undefined)}>
                {t("latestRequests")}
              </Button>
            )}
            {olderCursor && (
              <Button type="button" size="sm" variant="outline" disabled={actionIds.size > 0} onClick={() => onPageChange(olderCursor)}>
                {t("olderRequests")}
              </Button>
            )}
          </div>
        </div>
      )}
      {isLoading ? (
        <div className="flex items-center justify-center py-16 text-muted-foreground">
          {tc("loading")}
        </div>
      ) : error ? (
        <div className="flex items-center justify-center py-16 text-destructive">
          {tc("error")}
        </div>
      ) : (
        <ApprovalList
          approvals={filtered}
          actionIds={actionIds}
          emptyMessage={t(hasPagination || activeType ? "noMatchingApprovals" : "noApprovals")}
          onApprove={(id, hash) => void handleDecision(id, "approve", hash)}
          onReject={(id) => void handleDecision(id, "reject")}
        />
      )}
    </div>
  );
}
