"use client";

import { useCallback, useMemo, useRef, useState } from "react";
import type { Dispatch, ReactNode, SetStateAction } from "react";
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

type InboxStatus = "pending" | "approved";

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

function ApprovedWorkLink({ target, children }: { target: ApprovedWork; children: ReactNode }) {
  const t = useTranslations("approvals");
  const locale = useLocale();
  const { goalId, workItemId, approvalId } = target;
  const query = new URLSearchParams({ goal_id: goalId, work_item_id: workItemId, approval_id: approvalId });
  const descriptionId = `decision-${approvalId}`;

  return (
    <p className="flex flex-wrap items-center gap-2 text-sm">
      <span id={descriptionId} className="break-all">{children}</span>
      <a className="font-medium underline" aria-describedby={descriptionId} href={`/${locale}/workflows?${query}`}>
        {t("viewWorkItem")}
      </a>
    </p>
  );
}

function ApprovedWorkHistory({ approvals }: { approvals: ControlPlaneApproval[] }) {
  const t = useTranslations("approvals");
  const targets = approvals.flatMap((approval) => {
    if (approval?.status !== "approved" || approval.metadata?.execution_namespace !== "work_item_run") return [];
    const target = readApprovedWork(approval.goal_id, approval.work_item_id, approval.approval_id);
    return target ? [target] : [];
  });

  if (!targets.length) {
    return (
      <div className="flex items-center justify-center py-16 text-muted-foreground">
        {t("noApprovedWork")}
      </div>
    );
  }

  return (
    <ul className="space-y-2">
      {targets.map((target) => (
        <li key={target.approvalId} className="rounded-lg border bg-card p-4">
          <ApprovedWorkLink target={target}>
            {t("workItemId")} {target.workItemId} · {t("goalId")} {target.goalId} · {t("approvalId")} {target.approvalId}
          </ApprovedWorkLink>
        </li>
      ))}
    </ul>
  );
}

export function ApprovalsPageWidget() {
  const t = useTranslations("approvals");
  const [{ status, cursor }, setPage] = useState<{ status: InboxStatus; cursor?: string }>({ status: "pending" });
  const [activeType, setActiveType] = useState<string>();
  const [actionIds, setActionIds] = useState<ReadonlySet<string>>(() => new Set());
  const history = status === "approved";

  return (
    <div className="space-y-4">
      <PageHeader
        title={t(history ? "approvedWorkHistory" : "title")}
        description={t(history ? "approvedWorkHistoryDescription" : "description")}
        actions={
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={actionIds.size > 0}
            onClick={() => setPage({ status: history ? "pending" : "approved" })}
          >
            {t(history ? "pendingRequests" : "approvedWorkHistory")}
          </Button>
        }
      />
      <SWRConfig key={`${status}:${cursor ?? ""}`} value={{ provider: () => new Map() }}>
        <ApprovalInboxPage
          status={status}
          cursor={cursor}
          activeType={activeType}
          actionIds={actionIds}
          setActionIds={setActionIds}
          onPageChange={(cursor) => setPage({ status, cursor })}
          onTypeChange={setActiveType}
        />
      </SWRConfig>
    </div>
  );
}

function ApprovalInboxPage({
  status,
  cursor,
  activeType,
  actionIds,
  setActionIds,
  onPageChange,
  onTypeChange,
}: {
  status: InboxStatus;
  cursor: string | undefined;
  activeType: string | undefined;
  actionIds: ReadonlySet<string>;
  setActionIds: Dispatch<SetStateAction<ReadonlySet<string>>>;
  onPageChange: (cursor: string | undefined) => void;
  onTypeChange: (type: string | undefined) => void;
}) {
  const t = useTranslations("approvals");
  const tc = useTranslations("common");
  const [approvedWork, setApprovedWork] = useState<ApprovedWork[]>([]);
  const inboxRef = useRef<HTMLDivElement>(null);
  const history = status === "approved";
  const { data, error, isLoading, mutate } = useSWR(
    "approval-inbox",
    () => listControlPlaneApprovals({ status, limit: 200, cursor }),
    { refreshInterval: history ? 0 : 15000, dedupingInterval: 0 },
  );
  const page = error || isLoading ? undefined : data;
  const nextCursor = page?.next_cursor;
  const olderCursor = typeof nextCursor === "string" && nextCursor.trim()
    ? nextCursor
    : undefined;
  const hasPagination = Boolean(cursor || olderCursor);
  const approvals = useMemo(
    () => history ? [] : (page?.approvals ?? []).map(toApprovalListItem),
    [history, page?.approvals],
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
    [actionIds, page?.approvals, mutate, setActionIds, t, tc],
  );

  return (
    <div ref={inboxRef} className="space-y-4">
      {!history && (
        <>
          <div role="status" className="space-y-2 empty:hidden">
            {approvedWork.map((target) => (
              <ApprovedWorkLink key={target.approvalId} target={target}>
                {t("approved")} · {target.workItemId} · {target.approvalId}
              </ApprovedWorkLink>
            ))}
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
        </>
      )}
      {hasPagination && (
        <div className="flex flex-wrap items-center gap-2">
          {!history && <p className="text-sm text-muted-foreground">{t("pageScope")}</p>}
          <div className="ml-auto flex flex-wrap gap-2">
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
      ) : history ? (
        <ApprovedWorkHistory approvals={page?.approvals ?? []} />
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
