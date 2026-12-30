"use client";

import { useTranslations } from "next-intl";
import type { ApprovalRequest } from "@/lib/api/types";
import { ApprovalCard } from "@/entities/approval";
import {
  isPendingExecutionApproval,
  NativeWbsReviewCard,
  ScheduledWakeupReviewCard,
  WorkItemApprovalDetails,
  type ControlPlaneApproval,
  type NativeWbsReview,
  type ScheduledWakeupReview,
} from "@/entities/control-plane";
import { cn } from "@/lib/utils";

export type ApprovalListItem = ApprovalRequest & {
  record: ControlPlaneApproval;
  nativeReview: NativeWbsReview | null | undefined;
  wakeupReview: ScheduledWakeupReview | undefined;
};

interface ApprovalListProps {
  approvals: ApprovalListItem[];
  actionIds: ReadonlySet<string>;
  emptyMessage: string;
  onApprove: (id: string, reviewedIntentHash?: string) => void;
  onReject: (id: string) => void;
}

const URGENCY_ORDER = ["urgent", "normal", "low"] as const;

export function ApprovalList({
  approvals,
  actionIds,
  emptyMessage,
  onApprove,
  onReject,
}: ApprovalListProps) {
  const t = useTranslations("approvals");

  if (approvals.length === 0) {
    return (
      <div className="flex items-center justify-center py-16 text-muted-foreground">
        {emptyMessage}
      </div>
    );
  }

  const grouped = URGENCY_ORDER.reduce(
    (acc, urgency) => {
      const items = approvals.filter((a) => a.urgency === urgency);
      if (items.length > 0) {
        acc[urgency] = items;
      }
      return acc;
    },
    {} as Record<string, ApprovalListItem[]>,
  );

  return (
    <div className="space-y-6">
      {URGENCY_ORDER.map((urgency) => {
        const items = grouped[urgency];
        if (!items) return null;

        return (
          <section key={urgency}>
            <h3
              className={cn(
                "text-sm font-semibold mb-3",
                urgency === "urgent" && "text-red-600 dark:text-red-400",
              )}
            >
              {t(urgency)}
            </h3>
            <div className="space-y-3">
              {items.map((approval) => {
                const decision = {
                  disabled: actionIds.has(approval.id),
                  onApprove: (hash: string) => onApprove(approval.id, hash),
                  onReject: () => onReject(approval.id),
                };

                if (approval.nativeReview !== undefined) {
                  return (
                    <NativeWbsReviewCard
                      key={approval.id}
                      approval={approval.record}
                      review={approval.nativeReview}
                      {...decision}
                    />
                  );
                }
                if (approval.wakeupReview !== undefined) {
                  return (
                    <ScheduledWakeupReviewCard
                      key={approval.id}
                      review={approval.wakeupReview}
                      {...decision}
                    />
                  );
                }
                const executionReview = isPendingExecutionApproval(approval.record);
                return (
                  <ApprovalCard
                    key={approval.id}
                    approval={approval}
                    details={executionReview && <WorkItemApprovalDetails approval={approval.record} />}
                    disabled={decision.disabled}
                    onApprove={() => onApprove(approval.id)}
                    onReject={decision.onReject}
                  />
                );
              })}
            </div>
          </section>
        );
      })}
    </div>
  );
}
