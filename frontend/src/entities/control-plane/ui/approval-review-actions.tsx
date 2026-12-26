"use client";

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { Check, X } from "lucide-react";

import { Button } from "@/shared/ui/button";

const maxTimeoutMs = 2_147_483_647;

export type ApprovalReviewDecisionProps = {
  onApprove?: (intentHash: string) => void;
  onReject?: () => void;
  disabled?: boolean;
};

export function ApprovalReviewActions({
  intentHash,
  expiresAt,
  label,
  onApprove,
  onReject,
  disabled,
}: ApprovalReviewDecisionProps & { intentHash: string | null; expiresAt: string | null; label: string }) {
  const t = useTranslations("approvals");
  const [acknowledged, setAcknowledged] = useState(false);
  const deadline = expiresAt === null ? null : Date.parse(expiresAt);
  const [expired, setExpired] = useState(() => deadline !== null && Date.now() >= deadline);
  const canConfirm = Boolean(intentHash && onApprove);

  useEffect(() => {
    if (!canConfirm || expired || deadline === null) return;

    const scheduleExpiry = () =>
      setTimeout(() => {
        if (Date.now() >= deadline) setExpired(true);
        else timeout = scheduleExpiry();
      }, Math.min(deadline - Date.now(), maxTimeoutMs));

    let timeout = scheduleExpiry();
    return () => clearTimeout(timeout);
  }, [canConfirm, deadline, expired]);

  if (!onApprove && !onReject) return null;

  function checkExpiry() {
    if (deadline === null || Date.now() < deadline) return false;
    setExpired(true);
    return true;
  }

  return (
    <>
      {canConfirm && (
        <label className="flex items-start gap-2 text-sm wrap-anywhere">
          <input
            type="checkbox"
            className="mt-0.5 size-4 shrink-0 accent-primary"
            checked={acknowledged && !expired}
            disabled={disabled || expired}
            onChange={(event) => {
              if (!checkExpiry()) setAcknowledged(event.target.checked);
            }}
          />
          {label}
        </label>
      )}
      {canConfirm && expired && (
        <p role="status" className="text-sm text-muted-foreground">{t("reviewExpired")}</p>
      )}
      <div className="flex flex-wrap gap-2">
        {onApprove && (
          <Button
            type="button"
            size="sm"
            disabled={disabled || expired || !intentHash || !acknowledged}
            onClick={() => {
              if (disabled || expired || !intentHash || !acknowledged || checkExpiry()) return;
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
