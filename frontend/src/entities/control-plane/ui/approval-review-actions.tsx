"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { Check, X } from "lucide-react";

import { Button } from "@/shared/ui/button";

export type ApprovalReviewDecisionProps = {
  onApprove?: (intentHash: string) => void;
  onReject?: () => void;
  disabled?: boolean;
};

export function ApprovalReviewActions({
  intentHash,
  label,
  onApprove,
  onReject,
  disabled,
}: ApprovalReviewDecisionProps & { intentHash: string | null; label: string }) {
  const t = useTranslations("approvals");
  const [acknowledged, setAcknowledged] = useState(false);

  if (!onApprove && !onReject) return null;

  return (
    <>
      {intentHash && onApprove && (
        <label className="flex items-start gap-2 text-sm wrap-anywhere">
          <input
            type="checkbox"
            className="mt-0.5 size-4 shrink-0 accent-primary"
            checked={acknowledged}
            disabled={disabled}
            onChange={(event) => setAcknowledged(event.target.checked)}
          />
          {label}
        </label>
      )}
      <div className="flex flex-wrap gap-2">
        {onApprove && (
          <Button
            type="button"
            size="sm"
            disabled={disabled || !intentHash || !acknowledged}
            onClick={() => {
              if (disabled || !intentHash || !acknowledged) return;
              setAcknowledged(false);
              onApprove(intentHash);
            }}
          >
            <Check className="size-3.5" />
            {t("approve")}
          </Button>
        )}
        {onReject && (
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={disabled}
            onClick={() => {
              setAcknowledged(false);
              onReject();
            }}
          >
            <X className="size-3.5" />
            {t("reject")}
          </Button>
        )}
      </div>
    </>
  );
}
