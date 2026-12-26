"use client";

import { useTranslations } from "next-intl";

import type { ScheduledWakeupReview } from "../model/scheduled-wakeup-review";

import { ApprovalReviewActions, type ApprovalReviewDecisionProps } from "./approval-review-actions";

type ScheduledWakeupReviewCardProps = ApprovalReviewDecisionProps & {
  review: ScheduledWakeupReview;
};

function UtcTime({ value }: { value: string }) {
  return (
    <time dateTime={value}>
      {value.replace("T", " ").replace(/(?:Z|\+00:00)$/, " UTC")}
    </time>
  );
}

export function ScheduledWakeupReviewCard({
  review,
  ...decision
}: ScheduledWakeupReviewCardProps) {
  const t = useTranslations("approvals");
  const { evidence } = review;

  const fields = [
    ["approvalId", review.approvalId],
    ["wakeupCompany", review.companyId],
    ["wakeupAgent", review.agentId],
    ...(evidence ? [
      ["wakeupAction", "HTTP wakeup"],
      ["wakeupTrigger", "heartbeat"],
      ["wakeupStart", <UtcTime key="start" value={evidence.scheduledAt} />],
      ["wakeupInterval", evidence.intervalSeconds],
      ["wakeupCeiling", `${evidence.costCeilingUsd} (USD)`],
      ["wakeupExpiry", <UtcTime key="expiry" value={evidence.expiresAt} />],
    ] as const : []),
  ] as const;

  return (
    <article className="min-w-0 space-y-3 rounded-lg border bg-card p-4">
      <h4 className="text-sm font-semibold">{t("wakeupTitle")}</h4>
      <dl className="divide-y rounded-md border bg-muted/30 text-sm">
        {fields.map(([label, value]) => (
          <div
            key={label}
            className="grid grid-cols-[minmax(0,6rem)_minmax(0,1fr)] items-baseline gap-2 px-3 py-1.5 sm:grid-cols-[minmax(0,9rem)_minmax(0,1fr)]"
          >
            <dt className="text-xs text-muted-foreground wrap-anywhere">{t(label)}</dt>
            <dd className="tabular-nums wrap-anywhere">{value ?? "—"}</dd>
          </div>
        ))}
      </dl>
      {!evidence && (
        <p className="text-sm text-muted-foreground">{t("wakeupUnavailable")}</p>
      )}
      <ApprovalReviewActions
        key={JSON.stringify(review)}
        intentHash={evidence?.intentHash ?? null}
        expiresAt={evidence?.expiresAt ?? null}
        label={t("wakeupAcknowledge")}
        {...decision}
      />
    </article>
  );
}
