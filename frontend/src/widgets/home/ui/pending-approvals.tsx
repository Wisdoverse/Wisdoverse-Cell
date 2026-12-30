"use client";

import Link from "next/link";
import { useTranslations, useLocale } from "next-intl";
import { ArrowRight, InboxIcon } from "lucide-react";
import useSWR from "swr";

import { ApprovalCard } from "@/entities/approval";
import {
  readNativeWbsReview,
  readScheduledWakeupReview,
  ScheduledWakeupReviewCard,
  type ControlPlaneApproval,
} from "@/entities/control-plane";
import type { ApprovalRequest } from "@/lib/api/types";
import {
  formatHomeApprovalCount,
  HOME_PENDING_APPROVALS_KEY,
  listHomePendingApprovals,
} from "../model/control-plane-home";

function approvalUrgency(approval: ControlPlaneApproval): ApprovalRequest["urgency"] {
  const urgency = approval.metadata.urgency;
  if (urgency === "urgent" || urgency === "normal" || urgency === "low") {
    return urgency;
  }
  return "normal";
}

function toApprovalRequest(approval: ControlPlaneApproval, contextLink?: string): ApprovalRequest {
  return {
    id: approval.approval_id,
    source_agent_id: approval.source_agent_id,
    approval_type: approval.category,
    title: approval.proposed_action,
    summary: approval.reason || approval.risk,
    context_link: contextLink,
    urgency: approvalUrgency(approval),
    status: "pending",
    created_at: approval.created_at,
    resolved_at: approval.resolved_at ?? undefined,
    resolved_by: approval.resolved_by ?? undefined,
  };
}

export function PendingApprovals() {
  const t = useTranslations("home");
  const tc = useTranslations("common");
  const locale = useLocale();
  const { data, error, isLoading } = useSWR(HOME_PENDING_APPROVALS_KEY, listHomePendingApprovals);

  const approvals = data?.approvals.filter((approval) => approval.status === "pending") ?? [];
  const displayApprovals = approvals.slice(0, 3);

  return (
    <section className="space-y-4">
      <div className="flex items-center justify-between">
        <h2 className="text-lg font-semibold tracking-tight">
          {t("pendingApprovals")}
          {data && !isLoading && approvals.length > 0 && (
            <span className="ml-2 text-sm font-normal text-muted-foreground">
              ({formatHomeApprovalCount(approvals.length, data)})
            </span>
          )}
        </h2>
        <Link
          href={`/${locale}/approvals`}
          className="flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground transition-colors"
        >
          {t("viewAll")}
          <ArrowRight className="h-4 w-4" />
        </Link>
      </div>

      {isLoading ? (
        <div className="space-y-3">
          {[1, 2, 3].map((i) => (
            <div
              key={i}
              className="h-32 bg-muted animate-pulse rounded-xl"
            />
          ))}
        </div>
      ) : error ? (
        <p className="text-sm text-destructive">{tc("error")}</p>
      ) : displayApprovals.length > 0 ? (
        <div className="space-y-3">
          {displayApprovals.map((approval) => {
            const isNative = readNativeWbsReview(approval) !== undefined;
            const review = isNative ? undefined : readScheduledWakeupReview(approval);
            return review === undefined ? (
              <ApprovalCard
                key={approval.approval_id}
                approval={toApprovalRequest(approval, isNative ? undefined : approval.artifact_links[0])}
                preview
              />
            ) : (
              <ScheduledWakeupReviewCard key={approval.approval_id} review={review} />
            );
          })}
        </div>
      ) : (
        <div className="flex flex-col items-center justify-center rounded-xl border bg-card py-8 text-center">
          <InboxIcon className="h-8 w-8 text-muted-foreground mb-2" />
          <p className="text-sm text-muted-foreground">{t("noApprovals")}</p>
        </div>
      )}
    </section>
  );
}
