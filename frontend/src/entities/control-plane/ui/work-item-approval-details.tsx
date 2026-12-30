"use client";

import { useFormatter, useTranslations } from "next-intl";

import type { ControlPlaneApproval } from "../model/types";
import { readWorkItemApprovalDetails } from "../model/work-item-execution-review";

export function WorkItemApprovalDetails({ approval }: { approval: ControlPlaneApproval }) {
  const t = useTranslations("approvals");
  const format = useFormatter();
  const review = readWorkItemApprovalDetails(approval);
  if (!review) return null;

  const { isManualWake, workItemId, goalId, owners, expiresAt } = review;
  const showWork = !isManualWake || Boolean(workItemId);
  const unassigned = t("workItemReviewUnassigned");
  const fields = [
    ["approvalId", review.approvalId],
    ["workItemCompany", review.companyId],
    ...(showWork ? [["workItemId", workItemId]] as const : []),
    ...(goalId ? [["wbsGoal", goalId]] as const : []),
    ["workItemReviewExecutor", review.executorId],
    ...(showWork ? [
      ["workItemReviewAgentOwner", owners && (owners.agentId ?? unassigned)],
      ["workItemReviewUserOwner", owners && (owners.userId ?? unassigned)],
    ] as const : []),
    ["workItemReviewAdapter", review.adapter],
    ["workItemReviewCeiling", review.ceiling ? `${review.ceiling} (USD)` : undefined],
    ["workItemReviewExpiry", expiresAt && (
      <time dateTime={expiresAt}>
        {format.dateTime(new Date(expiresAt), {
          year: "numeric",
          month: "short",
          day: "numeric",
          hour: "numeric",
          minute: "2-digit",
          second: "2-digit",
          timeZone: "UTC",
          timeZoneName: "short",
        })}
      </time>
    )],
  ] as const;

  return (
    <>
      {isManualWake && <p className="mb-2 text-sm text-muted-foreground">{t("manualWakeReviewNotice")}</p>}
      <dl className="grid gap-x-3 gap-y-2 rounded-md border bg-muted/30 p-3 text-xs sm:grid-cols-2">
        {fields.map(([label, value]) => (
          <div key={label} className="min-w-0">
            <dt className="text-muted-foreground">{t(label)}</dt>
            <dd className="font-medium tabular-nums wrap-anywhere">{value ?? t("workItemReviewUnavailable")}</dd>
          </div>
        ))}
      </dl>
    </>
  );
}
