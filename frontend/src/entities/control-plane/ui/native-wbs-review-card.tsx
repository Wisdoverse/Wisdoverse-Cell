"use client";

import { useTranslations } from "next-intl";

import type { NativeWbsReview } from "../model/native-wbs-review";
import type { ControlPlaneApproval } from "../model/types";
import { readUtcTimestamp } from "../model/utc-timestamp";
import { ApprovalReviewActions, type ApprovalReviewDecisionProps } from "./approval-review-actions";

type NativeWbsReviewCardProps = ApprovalReviewDecisionProps & {
  approval: ControlPlaneApproval;
  review: NativeWbsReview | null;
};

export function NativeWbsReviewCard({ approval, review, ...decision }: NativeWbsReviewCardProps) {
  const t = useTranslations("approvals");
  const expiresAt = readUtcTimestamp(approval.expires_at);
  const fields = [
    ["approvalId", approval.approval_id],
    ["wakeupCompany", approval.company_id],
    ["wakeupAgent", approval.source_agent_id],
    ["wbsGoal", approval.goal_id],
    ["wbsWorkItem", approval.work_item_id],
    ["wbsIntakeRun", approval.run_id],
    ["wbsProject", review?.project_id],
    ["wbsParent", review?.parent_wp_id],
    ["wakeupExpiry", expiresAt?.replace("T", " ").replace(/(?:Z|\+00:00)$/, " UTC")],
    ["risk", approval.risk],
    ["rollback", approval.rollback_note],
  ] as const;
  const reviewKey = JSON.stringify([
    approval.proposed_action, approval.reason, approval.expires_at, approval.trace_id, fields, review,
  ]);

  return (
    <article className="min-w-0 space-y-3 rounded-lg border bg-card p-4 wrap-anywhere">
      <h4 className="whitespace-pre-wrap text-sm font-semibold">{approval.proposed_action}</h4>
      {approval.reason && (
        <p className="whitespace-pre-wrap text-sm text-muted-foreground">{approval.reason}</p>
      )}
      <dl className="divide-y rounded-md border bg-muted/30 text-sm">
        {fields.map(([label, value]) => value && (
          <div
            key={label}
            className="grid grid-cols-[minmax(0,5rem)_minmax(0,1fr)] items-baseline gap-2 px-3 py-1.5 sm:grid-cols-[minmax(0,9rem)_minmax(0,1fr)]"
          >
            <dt className="text-xs text-muted-foreground">{t(label)}</dt>
            <dd className="whitespace-pre-wrap tabular-nums">{value}</dd>
          </div>
        ))}
      </dl>
      {review ? (
        <section className="space-y-2">
          <h5 className="text-sm font-semibold">{t("wbsPlan")}</h5>
          <ol className="list-decimal space-y-2 ps-5 text-sm">
            {review.stories.map((story, storyIndex) => (
              <li key={storyIndex} className="space-y-1">
                <div className="flex items-baseline justify-between gap-2 font-medium">
                  <span className="min-w-0 whitespace-pre-wrap">{story.subject}</span>
                  <span className="shrink-0 tabular-nums">{t("wbsHours", { hours: story.estimated_hours })}</span>
                </div>
                <ol className="list-decimal space-y-1 ps-4">
                  {story.tasks.map((task, taskIndex) => (
                    <li key={taskIndex}>
                      <div className="flex items-baseline justify-between gap-2">
                        <span className="min-w-0 whitespace-pre-wrap">{task.subject}</span>
                        <span className="shrink-0 tabular-nums">{t("wbsHours", { hours: task.estimated_hours })}</span>
                      </div>
                    </li>
                  ))}
                </ol>
              </li>
            ))}
          </ol>
        </section>
      ) : (
        <p className="text-sm text-muted-foreground">{t("wbsUnavailable")}</p>
      )}
      <ApprovalReviewActions
        key={reviewKey}
        intentHash={review?.intent_hash ?? null}
        expiresAt={expiresAt}
        label={t("wbsAcknowledge")}
        {...decision}
      />
    </article>
  );
}
