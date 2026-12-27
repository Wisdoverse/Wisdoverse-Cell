"use client";

import { useTranslations } from "next-intl";
import { useRef, useState } from "react";

import { inspectParentDelivery, ParentDeliveryCommandUnconfirmed, type ParentDelivery, type ParentDeliveryScope } from "@/entities/control-plane";
import { Button } from "@/shared/ui/button";

type Props = {
  scope: ParentDeliveryScope;
  onSelectEvidence: (runId: string) => void;
};

function confirmsCommand(command: "start" | "complete", original: ParentDelivery | undefined, progress: ParentDelivery) {
  if (!original?.wbs_approval_id || progress.wbs_approval_id !== original.wbs_approval_id) return false;
  const originalRunId = original.delivery_run_id;
  if (originalRunId && progress.delivery_run_id !== originalRunId) return false;
  if (progress.status === "reconciliation_required" || progress.status === "rejected") return true;
  if (!progress.delivery_run_id) return false;
  if (command === "complete" && !originalRunId) return false;
  if (progress.status === "completed") {
    return Boolean(progress.evidence_artifact_id && progress.evidence_artifact_hash);
  }
  return command === "start" && (
    progress.status === "writing" || progress.status === "released" || progress.status === "ready_to_complete"
  );
}

export function ParentDeliveryReview(props: Props) {
  const { company_id, goal_id, work_item_id, intake_run_id, parent_wp_id } = props.scope;
  return <ScopedParentDeliveryReview key={JSON.stringify([company_id, goal_id, work_item_id, intake_run_id, parent_wp_id])} {...props} />;
}

function ScopedParentDeliveryReview({ scope, onSelectEvidence }: Props) {
  const t = useTranslations("parentDelivery");
  const inFlight = useRef(false);
  const [delivery, setDelivery] = useState<ParentDelivery>();
  const [pending, setPending] = useState(false);
  const [failure, setFailure] = useState<"unavailable" | "unconfirmed">();

  async function load(command?: "start" | "complete") {
    if (inFlight.current) return;
    inFlight.current = true;
    setPending(true);
    setFailure(undefined);
    try {
      const progress = await inspectParentDelivery(scope, command).catch((error: unknown) => {
        if (!command || !(error instanceof ParentDeliveryCommandUnconfirmed)) throw error;
        return inspectParentDelivery(scope).catch(() => undefined);
      });
      if (!progress || (command && !confirmsCommand(command, delivery, progress))) {
        setFailure("unconfirmed");
        setDelivery(undefined);
      } else {
        setDelivery(progress);
      }
    } catch {
      setFailure("unavailable");
      setDelivery(undefined);
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  return (
    <section aria-label={t("title")} aria-busy={pending} className="space-y-2 border-t pt-3">
      <h4 className="text-sm font-semibold">{t("parent", { id: scope.parent_wp_id })}</h4>
      <Button type="button" size="sm" variant="outline" disabled={pending} onClick={() => void load()}>{t("refresh")}</Button>
      {failure && <p role="alert" className="text-sm text-destructive">{t(failure)}</p>}
      {delivery && (
        <>
          <p role="status" className="text-sm">{t(delivery.status)}</p>
          {delivery.wbs_approval_id && <p className="break-all text-xs">{t("approval", { id: delivery.wbs_approval_id })}</p>}
          {delivery.status === "ready_for_release" && <Button type="button" size="sm" disabled={pending}
            onClick={() => void load("start")}>{t("start")}</Button>}
          {delivery.children.length > 0 && (
            <ul className="divide-y rounded-md border px-3" aria-label={t("children")}>
              {delivery.children.map((row) => (
                <li key={row.child_wp_id} className="space-y-1 py-2 text-xs">
                  <div className="font-medium">{t("child", { id: row.child_wp_id })} · {t(`states.${row.status}`)}</div>
                  {row.task_id && <p className="break-all">{t("task", { id: row.task_id })}</p>}
                  {row.workflow_id && <p className="break-all">{t("workflow", { id: row.workflow_id })}</p>}
                  {row.qa_receipt && (
                    <details>
                      <summary className="cursor-pointer">{t("qa", { verdict: row.qa_receipt.verdict, project: row.qa_receipt.gitlab_project_id, mr: row.qa_receipt.mr_iid })}</summary>
                      <dl className="mt-1 grid gap-1 break-all font-mono">
                        <dt>{t("qaRun")}</dt><dd>{row.qa_receipt.run_id}</dd>
                        <dt>{t("revision")}</dt><dd>{row.qa_receipt.source_evidence.head_sha}</dd>
                        <dt>{t("report")}</dt><dd>{row.qa_receipt.source_evidence.report_sha256}</dd>
                        <dt>{t("manifest")}</dt><dd>{row.qa_receipt.source_evidence.manifest_sha256}</dd>
                        <dt>{t("target")}</dt><dd>{row.qa_receipt.source_evidence.runtime_target} · {t("files", { count: row.qa_receipt.source_evidence.files_checked })}</dd>
                      </dl>
                      {row.forge_source_provenance === "unverified" && <p className="mt-1 text-muted-foreground">{t("providerEvidence")}</p>}
                    </details>
                  )}
                </li>
              ))}
            </ul>
          )}
          {delivery.status === "ready_to_complete" && <Button type="button" size="sm" disabled={pending}
            onClick={() => void load("complete")}>{t("complete")}</Button>}
          {delivery.status === "completed" && delivery.evidence_artifact_id && delivery.evidence_artifact_hash && delivery.delivery_run_id && (
            <div className="space-y-1 break-all">
              <p className="text-xs">{delivery.evidence_artifact_id}</p>
              <p className="font-mono text-xs">{delivery.evidence_artifact_hash}</p>
              <Button type="button" size="sm" variant="outline"
                onClick={() => delivery.delivery_run_id && onSelectEvidence(delivery.delivery_run_id)}>{t("openEvidence")}</Button>
            </div>
          )}
        </>
      )}
    </section>
  );
}
