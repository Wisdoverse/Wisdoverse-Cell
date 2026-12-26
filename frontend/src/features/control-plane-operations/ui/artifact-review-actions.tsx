"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";

import type { ControlPlaneArtifact, ControlPlaneWorkItemAcceptRequest } from "@/entities/control-plane";
import { Button } from "@/shared/ui/button";
import { Input } from "@/shared/ui/input";

export function ArtifactReviewActions({
  artifact,
  workItemId,
  canAccept,
  busy,
  onReview,
}: {
  artifact: ControlPlaneArtifact;
  workItemId: string;
  canAccept: boolean;
  busy: boolean;
  onReview: (id: string, payload: ControlPlaneWorkItemAcceptRequest) => Promise<void>;
}) {
  const t = useTranslations("controlPlane");
  const [reason, setReason] = useState("");
  const disabled = busy || !reason.trim();

  async function submit(verdict: ControlPlaneWorkItemAcceptRequest["verdict"]) {
    try {
      await onReview(workItemId, {
        company_id: artifact.company_id,
        artifact_id: artifact.artifact_id,
        actor_id: "human:operator",
        verdict,
        reason: reason.trim(),
      });
      setReason("");
    } catch {
      // The workbench displays the action error.
    }
  }

  return (
    <div className="mt-3 flex flex-wrap gap-2">
      <Input
        aria-label={t("reviewReason")}
        value={reason}
        onChange={(event) => setReason(event.target.value)}
        placeholder={t("reviewReasonRequired")}
        disabled={busy}
      />
      {canAccept && (
        <Button size="sm" disabled={disabled} onClick={() => void submit("accepted")}>
          {t("acceptArtifact")}
        </Button>
      )}
      <Button size="sm" variant="outline" disabled={disabled} onClick={() => void submit("rejected")}>
        {t("rejectArtifact")}
      </Button>
    </div>
  );
}
