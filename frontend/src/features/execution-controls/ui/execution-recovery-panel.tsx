"use client";

import { useRef, useState } from "react";
import { useTranslations } from "next-intl";

import { useUnresolvedExecutions, type ControlPlaneAgentRun } from "@/entities/control-plane";
import { ApiClientError } from "@/lib/api/client";
import { Button } from "@/shared/ui/button";
import { Input } from "@/shared/ui/input";

import { recoverAbandonedExecution } from "../api/execution-controls";

type RecoveryPanelProps = {
  companyId: string;
  unresolvedCount: number;
  activeRun?: ControlPlaneAgentRun;
  onRefresh: () => void;
};

function RecoveryForm({ pending, onRecover }: {
  pending: boolean;
  onRecover: (reason: string) => Promise<boolean | undefined>;
}) {
  const t = useTranslations("executionControls");
  const [reason, setReason] = useState("");
  const [effectsReviewed, setEffectsReviewed] = useState(false);
  const [failed, setFailed] = useState(false);
  const canSubmit = !pending && !!reason.trim() && effectsReviewed;

  async function submit() {
    if (!canSubmit) return;
    setFailed(false);
    if (await onRecover(reason.trim()) === false) {
      setEffectsReviewed(false);
      setFailed(true);
    }
  }

  return (
    <form className="space-y-2 border-t pt-3" onSubmit={(event) => {
      event.preventDefault();
      void submit();
    }}>
      <p className="text-xs text-muted-foreground">{t("recoveryDescription")}</p>
      {failed && <p role="alert" className="text-sm text-destructive">{t("recoveryFailed")}</p>}
      <Input
        aria-label={t("recoveryReason")}
        value={reason}
        onChange={(event) => setReason(event.target.value)}
        placeholder={t("recoveryReasonPlaceholder")}
        disabled={pending}
      />
      <label className="flex items-start gap-2 text-xs leading-5">
        <input
          type="checkbox"
          checked={effectsReviewed}
          onChange={(event) => setEffectsReviewed(event.target.checked)}
          disabled={pending}
        />
        <span>{t("effectsReviewed")}</span>
      </label>
      <Button type="submit" size="sm" variant="outline" disabled={!canSubmit}>{t("recover")}</Button>
    </form>
  );
}

export function ExecutionRecoveryPanel(props: RecoveryPanelProps) {
  return <CompanyExecutionRecovery key={props.companyId} {...props} />;
}

function CompanyExecutionRecovery({ companyId, unresolvedCount, activeRun, onRefresh }: RecoveryPanelProps) {
  const t = useTranslations("executionControls");
  const [page, setPage] = useState<{ cursor?: string }>();
  const [selection, setSelection] = useState<{ runId: string; legacyError?: ApiClientError }>();
  const [settled, setSettled] = useState(() => new Set<string>());
  const [completion, setCompletion] = useState<string>();
  const [pending, setPending] = useState(false);
  const submitting = useRef(false);
  const query = useUnresolvedExecutions(page ? companyId : undefined, page?.cursor);
  const processRun = activeRun?.company_id === companyId && activeRun.status === "running" &&
    activeRun.metadata.adapter_type === "process" ? activeRun : undefined;
  const legacyError = query.error instanceof ApiClientError && (query.error.status === 404 || query.error.status === 405)
    ? query.error : undefined;
  const legacyRun = page && legacyError && processRun && !settled.has(processRun.run_id)
    ? processRun : undefined;
  const data = page && !query.error && !query.isLoading ? query.data : undefined;
  const nextCursor = data?.next_cursor;
  const items = data?.items.filter((lease) => !settled.has(lease.run_id)) ?? [];
  const selectedRunId = selection?.legacyError
    ? (selection.legacyError === legacyError && legacyRun?.run_id === selection.runId ? selection.runId : undefined)
    : items.find((lease) => lease.run_id === selection?.runId && lease.expired && lease.agent_id)?.run_id;

  if (selection && !selectedRunId) setSelection(undefined);
  if (!page && unresolvedCount <= 0 && !processRun && !completion) return null;

  function showPage(next?: { cursor?: string }) {
    setSelection(undefined);
    setPage(next);
  }

  function reviewRun(runId: string) {
    setCompletion(undefined);
    setSelection({ runId, legacyError });
  }

  async function recover(runId: string, reason: string) {
    if (submitting.current) return;
    submitting.current = true;
    setPending(true);
    try {
      const receipt = await recoverAbandonedExecution(runId, {
        company_id: companyId,
        reason,
        effects_reconciled: true,
      });
      if (
        receipt.run_id !== runId ||
        receipt.state !== "failed" ||
        receipt.handoff !== "operator_reviewed_retry"
      ) return false;
      setSettled((previous) => new Set(previous).add(runId));
      setCompletion(t("recoveryCompleted", { state: receipt.state, handoff: receipt.handoff }));
      setSelection(undefined);
    } catch {
      return false;
    } finally {
      submitting.current = false;
      setPending(false);
    }
    void query.mutate();
    onRefresh();
    return true;
  }

  const form = selectedRunId && (
    <RecoveryForm pending={pending} onRecover={(reason) => recover(selectedRunId, reason)} />
  );

  return (
    <div className="mt-3 space-y-3 border-t pt-3">
      {(page || unresolvedCount > 0 || processRun) && (
        <Button type="button" size="sm" variant="outline" aria-expanded={!!page} disabled={pending} onClick={() => showPage(page ? undefined : {})}>
          {t(page ? "hideRecovery" : "viewRecovery")}
        </Button>
      )}
      {completion && <p role="status" className="text-sm">{completion}</p>}
      {page && (
        <>
          {query.error ? (
            <div className="space-y-2">
              <p role="alert" className="text-sm text-destructive">{t("listFailed")}</p>
              <Button type="button" size="sm" variant="outline" disabled={pending} onClick={() => {
                setSelection(undefined);
                void query.mutate();
              }}>
                {t("retryList")}
              </Button>
              {legacyRun && (
                <div className="space-y-2 rounded-lg border p-3">
                  <p className="text-xs text-muted-foreground">{t("legacyRecovery")}</p>
                  <code className="block wrap-anywhere text-xs">{legacyRun.run_id}</code>
                  <Button type="button" size="sm" variant="outline" disabled={pending} aria-pressed={!!selectedRunId} onClick={() => reviewRun(legacyRun.run_id)}>
                    {t("reviewRun")}
                  </Button>
                  {form}
                </div>
              )}
            </div>
          ) : query.isLoading ? (
            <p role="status" className="text-sm text-muted-foreground">{t("loading")}</p>
          ) : items.length > 0 ? (
            <ul className="space-y-2">
              {items.map((lease) => (
                <li key={lease.run_id} className="space-y-2 rounded-lg border bg-background/70 p-3">
                  <code className="block wrap-anywhere text-xs">{lease.run_id}</code>
                  <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground">
                    <span className="wrap-anywhere">{lease.resource_id}</span>
                    {lease.agent_id && <span className="wrap-anywhere">{lease.agent_id}</span>}
                    <span>{lease.state}</span>
                    <time dateTime={lease.expires_at}>{t("expiresAt", { time: lease.expires_at })}</time>
                  </div>
                  {!lease.agent_id ? (
                    <p className="text-xs text-muted-foreground">{t("agentMissing")}</p>
                  ) : !lease.expired ? (
                    <p className="text-xs text-muted-foreground">{t("awaitingExpiry")}</p>
                  ) : (
                  <Button type="button" size="sm" variant="outline" disabled={pending} aria-pressed={selectedRunId === lease.run_id} onClick={() => reviewRun(lease.run_id)}>
                      {t("reviewRun")}
                    </Button>
                  )}
                  {selectedRunId === lease.run_id && form}
                </li>
              ))}
            </ul>
          ) : data && (
            <p className="text-sm text-muted-foreground">{t("noExecutionsOnPage")}</p>
          )}
          {(page.cursor || nextCursor) && (
            <div className="flex flex-wrap gap-2">
              {page.cursor && (
                <Button type="button" size="sm" variant="outline" disabled={pending} onClick={() => showPage({})}>
                  {t("firstPage")}
                </Button>
              )}
              {nextCursor && (
                <Button type="button" size="sm" variant="outline" disabled={pending} onClick={() => showPage({ cursor: nextCursor })}>
                  {t("nextPage")}
                </Button>
              )}
            </div>
          )}
        </>
      )}
    </div>
  );
}
