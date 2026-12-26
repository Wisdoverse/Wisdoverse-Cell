"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { Check, X } from "lucide-react";

import { Button } from "@/shared/ui/button";

import type { ScheduledWakeupReview } from "../model/scheduled-wakeup-review";

type ScheduledWakeupReviewCardProps = {
  review: ScheduledWakeupReview | null;
  onApprove?: (intentHash: string) => void;
  onReject?: () => void;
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
  onApprove,
  onReject,
}: ScheduledWakeupReviewCardProps) {
  const t = useTranslations("approvals");
  const [acknowledged, setAcknowledged] = useState<ScheduledWakeupReview | null>(null);
  const canApprove = review !== null && acknowledged === review;

  const fields = review && ([
    ["wakeupCompany", review.companyId],
    ["wakeupAgent", review.agentId],
    ["wakeupAction", "HTTP wakeup"],
    ["wakeupTrigger", "heartbeat"],
    ["wakeupStart", <UtcTime key="start" value={review.scheduledAt} />],
    ["wakeupInterval", review.intervalSeconds],
    ["wakeupCeiling", `${review.costCeilingUsd} (USD)`],
    ["wakeupExpiry", <UtcTime key="expiry" value={review.expiresAt} />],
  ] as const);

  return (
    <article className="min-w-0 space-y-3 rounded-lg border bg-card p-4">
      <h4 className="text-sm font-semibold">{t("wakeupTitle")}</h4>
      {fields ? (
        <dl className="divide-y rounded-md border bg-muted/30 text-sm">
          {fields.map(([label, value]) => (
            <div
              key={label}
              className="grid grid-cols-[minmax(0,6rem)_minmax(0,1fr)] items-baseline gap-2 px-3 py-1.5 sm:grid-cols-[minmax(0,9rem)_minmax(0,1fr)]"
            >
              <dt className="text-xs text-muted-foreground wrap-anywhere">{t(label)}</dt>
              <dd className="tabular-nums wrap-anywhere">{value}</dd>
            </div>
          ))}
        </dl>
      ) : (
        <p className="text-sm text-muted-foreground">{t("wakeupUnavailable")}</p>
      )}
      {review && onApprove && (
        <label className="flex items-start gap-2 text-sm">
          <input
            type="checkbox"
            className="mt-0.5 size-4 shrink-0 accent-primary"
            checked={canApprove}
            onChange={(event) => setAcknowledged(event.target.checked ? review : null)}
          />
          {t("wakeupAcknowledge")}
        </label>
      )}
      {(onApprove || onReject) && (
        <div className="flex flex-wrap gap-2">
          {onApprove && (
            <Button
              type="button"
              size="sm"
              disabled={!canApprove}
              onClick={() => {
                if (!canApprove) return;
                setAcknowledged(null);
                onApprove(review.intentHash);
              }}
            >
              <Check className="size-3.5" />
              {t("approve")}
            </Button>
          )}
          {onReject && (
            <Button type="button" size="sm" variant="outline" onClick={onReject}>
              <X className="size-3.5" />
              {t("reject")}
            </Button>
          )}
        </div>
      )}
    </article>
  );
}
