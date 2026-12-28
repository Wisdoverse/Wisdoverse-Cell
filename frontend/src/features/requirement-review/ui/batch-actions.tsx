"use client";

import { useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { toast } from "sonner";
import { Check, X } from "lucide-react";
import { Button } from "@/shared/ui/button";
import { Textarea } from "@/shared/ui/textarea";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/shared/ui/dialog";
import { useDialogFocusReturn } from "@/shared/ui/use-dialog-focus-return";
import { batchConfirm, batchReject } from "@/lib/api/feedback";
import type { Requirement } from "@/lib/api/types";

interface BatchActionsProps {
  selected: Requirement[];
  onComplete: () => void;
}

export function BatchActions({ selected, onComplete }: BatchActionsProps) {
  const t = useTranslations("requirements");
  const tc = useTranslations("common");
  const [decision, setDecision] = useState<"confirm" | "reject" | null>(null);
  const [reason, setReason] = useState("");
  const [loading, setLoading] = useState(false);
  const inFlight = useRef(false);
  const { onOpenAutoFocus, onCloseAutoFocus, clearOpener } = useDialogFocusReturn();
  const canConfirm = selected.every(({ status }) => status === "pending" || status === "changed");
  const canReject = selected.every(({ status }) =>
    status === "pending" || status === "changed" || status === "confirmed",
  );
  const rejecting = decision === "reject";
  const canSubmit = decision !== null && (rejecting ? canReject && !!reason.trim() : canConfirm);

  const closeDialog = () => {
    if (inFlight.current) return;
    setDecision(null);
    setReason("");
  };

  const submitDecision = async () => {
    if (inFlight.current || !canSubmit) return;
    inFlight.current = true;
    setLoading(true);
    const ids = selected.map(({ id }) => id);
    try {
      const { succeeded, total } = rejecting ? await batchReject(ids, reason) : await batchConfirm(ids);
      if (succeeded === 0) {
        toast.error(t("batchDecisionNone"));
      } else {
        const message = t(rejecting ? "batchRejectSuccess" : "batchConfirmSuccess", { succeeded, total });
        if (succeeded === total) toast.success(message);
        else toast.warning(message);
      }
    } catch {
      toast.error(t("batchDecisionUnknown"));
    } finally {
      clearOpener();
      inFlight.current = false;
      setLoading(false);
      closeDialog();
      onComplete();
    }
  };

  return (
    <>
      <div className="flex items-center gap-3 rounded-lg border bg-muted/50 px-4 py-2">
        <span className="text-sm font-medium">
          {t("selectedCount", { count: selected.length })}
        </span>
        <Button
          size="sm"
          variant="outline"
          className="text-green-600 border-green-200 hover:bg-green-50"
          onClick={() => setDecision("confirm")}
          disabled={loading || !canConfirm}
        >
          <Check className="mr-1 h-4 w-4" />
          {t("batchConfirm")}
        </Button>
        <Button
          size="sm"
          variant="outline"
          className="text-red-600 border-red-200 hover:bg-red-50"
          onClick={() => setDecision("reject")}
          disabled={loading || !canReject}
        >
          <X className="mr-1 h-4 w-4" />
          {t("batchReject")}
        </Button>
      </div>

      <Dialog open={decision !== null} onOpenChange={(open) => !open && closeDialog()}>
        <DialogContent
          className="max-h-[calc(100dvh-2rem)] overflow-y-auto"
          showCloseButton={!loading}
          onOpenAutoFocus={onOpenAutoFocus}
          onCloseAutoFocus={onCloseAutoFocus}
        >
          <DialogHeader>
            <DialogTitle>{t(rejecting ? "batchReject" : "batchConfirm")}</DialogTitle>
            <DialogDescription>
              {t(rejecting ? "batchRejectMessage" : "batchConfirmMessage", { count: selected.length })}
            </DialogDescription>
          </DialogHeader>
          <ul className="list-disc space-y-2 pl-5 text-sm wrap-break-word">
            {selected.map(({ id, title }) => (
              <li key={id}>
                {title}
                <span className="block font-mono text-xs text-muted-foreground">{id}</span>
              </li>
            ))}
          </ul>
          {rejecting && (
            <Textarea
              aria-label={t("rejectReason")}
              placeholder={t("rejectReasonPlaceholder")}
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              disabled={loading}
              rows={3}
            />
          )}
          <DialogFooter>
            <Button variant="outline" onClick={closeDialog} disabled={loading}>
              {tc("cancel")}
            </Button>
            <Button
              variant={rejecting ? "destructive" : "default"}
              onClick={submitDecision}
              disabled={loading || !canSubmit}
            >
              {tc(rejecting ? "reject" : "confirm")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
