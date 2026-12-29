"use client";

import { useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";

import type {
  ControlPlaneAgentRun,
  ControlPlaneWorkItemRunRequest,
  ControlPlaneWorkItemRunResult,
} from "@/entities/control-plane";
import {
  confirmNativeDelivery,
  getNativeDeliveryReview,
  queueNativeDelivery,
  readNativeIntakeResponse,
  readNativeIntakeRun,
  StatusBadge,
  type NativeDeliveryReview,
  type NativeDeliveryScope,
  type NativeIntakeBinding,
} from "@/entities/requirement";
import { Button } from "@/shared/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/shared/ui/dialog";
import { Input } from "@/shared/ui/input";
import { Label } from "@/shared/ui/label";
import { Textarea } from "@/shared/ui/textarea";

import { ParentDeliveryReview } from "./parent-delivery";

interface NativeIntakeProps {
  scope: NativeDeliveryScope;
  activeRun?: ControlPlaneAgentRun;
  canRun: boolean;
  busy: boolean;
  approvedExecutionKey?: string;
  blockedExecutionKeys: ReadonlySet<string>;
  onRun: (id: string, body: ControlPlaneWorkItemRunRequest) => Promise<ControlPlaneWorkItemRunResult>;
  onSelectRun: (id: string) => void;
  onSelectEvidence: (id: string) => void;
}

export function NativeRequirementIntake({
  scope, activeRun, canRun, busy, approvedExecutionKey, blockedExecutionKeys, onRun, onSelectRun, onSelectEvidence,
}: NativeIntakeProps) {
  const t = useTranslations("nativeRequirementIntake");
  const headingId = useId();
  const contentId = useId();
  const mounted = useRef(false);
  const inFlight = useRef(false);
  const attempt = useRef<{ content: string; key: string }>(null);
  const [content, setContent] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<"intakeFailed" | "unverifiedOutput">();

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const run = readNativeIntakeRun(activeRun, scope);
  const showReview = run && !pending && !error;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const text = content.trim();
    if (!text || !canRun || busy || inFlight.current) return;
    if (attempt.current?.content !== text || blockedExecutionKeys.has(attempt.current.key)) {
      attempt.current = { content: text, key: globalThis.crypto.randomUUID() };
    }
    inFlight.current = true;
    setPending(true);
    setError(undefined);
    try {
      const result = await onRun(scope.work_item_id, {
        company_id: scope.company_id,
        agent_id: "requirement-manager",
        input: { action: "ingest", content: text },
        idempotency_key: approvedExecutionKey ?? attempt.current.key,
      });
      if (!mounted.current) return;
      const intake = readNativeIntakeResponse(result, scope);
      if (!intake) {
        setError("unverifiedOutput");
        return;
      }
      onSelectRun(intake.binding.control_plane_run_id);
    } catch {
      setError("intakeFailed");
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  return (
    <section aria-labelledby={headingId} aria-busy={pending} className="space-y-3 border-t pt-3">
      <h3 id={headingId} className="text-sm font-semibold">{t("title")}</h3>
      {canRun && (
        <form className="space-y-2" onSubmit={(event) => void submit(event)}>
          <Label htmlFor={contentId}>{t("sourceText")}</Label>
          <Textarea id={contentId} rows={3} value={content}
            disabled={busy || pending} required onChange={(event) => setContent(event.target.value)} />
          <Button type="submit" size="sm" disabled={busy || pending || !content.trim()}>
            {pending ? t("recordingIntake") : t("runIntake")}
          </Button>
        </form>
      )}
      {error && <p role="alert" className="text-sm text-destructive">{t(error)}</p>}
      {showReview && (
        <DeliveryReview
          key={[run.binding.control_plane_run_id, run.binding.native_request_hash, ...run.requirementIds].join(":")}
          scope={scope}
          binding={run.binding}
          requirementIds={run.requirementIds}
          onSelectEvidence={onSelectEvidence}
        />
      )}
    </section>
  );
}

function DeliveryReview({
  scope, binding, requirementIds, onSelectEvidence,
}: { scope: NativeDeliveryScope; binding: NativeIntakeBinding; requirementIds: string[]; onSelectEvidence: (id: string) => void }) {
  const t = useTranslations("nativeRequirementIntake");
  const requirements = useTranslations("requirements");
  const common = useTranslations("common");
  const fields = useId();
  const inFlight = useRef(false);
  const projectField = useRef<HTMLInputElement>(null);
  const [id, setId] = useState(requirementIds[0]);
  const [review, setReview] = useState<NativeDeliveryReview>();
  const [queued, setQueued] = useState<ReadonlyMap<string, number>>(() => new Map());
  const [pending, setPending] = useState(false);
  const [confirmationOpen, setConfirmationOpen] = useState(false);
  const [project, setProject] = useState("");
  const [workPackage, setWorkPackage] = useState("");
  const [reason, setReason] = useState("");
  const [error, setError] = useState<"reviewFailed" | "confirmationFailed" | "handoffFailed">();

  const parentWpId = queued.get(id) ?? review?.handoff_wp_id;
  const projectId = Number(project);
  const workPackageId = Number(workPackage);
  const confirmed = review?.status === "confirmed" && Boolean(review.confirmed_by?.trim());
  const canConfirm = review?.status === "pending" || review?.status === "changed";
  const canQueue = confirmed && [projectId, workPackageId].every((value) => Number.isSafeInteger(value) && value > 0) && reason.trim();

  useEffect(() => {
    if (confirmed) projectField.current?.focus();
  }, [confirmed]);

  async function loadReview() {
    if (inFlight.current) return;
    inFlight.current = true;
    setPending(true);
    setReview(undefined);
    setError(undefined);
    try {
      setReview(await getNativeDeliveryReview(id, scope, binding));
    } catch {
      setError("reviewFailed");
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  async function confirm() {
    if (inFlight.current || !review || !canConfirm) return;
    inFlight.current = true;
    setPending(true);
    setError(undefined);
    try {
      await confirmNativeDelivery(id, {
        ...scope,
        requirement_hash: review.requirement_hash,
        native_intake: review.native_intake,
      });
      setReview(await getNativeDeliveryReview(id, scope, binding));
    } catch {
      setReview(undefined);
      setError("confirmationFailed");
    } finally {
      inFlight.current = false;
      setConfirmationOpen(false);
      setPending(false);
    }
  }

  async function handoff(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current || parentWpId || !canQueue || !review) return;
    inFlight.current = true;
    setPending(true);
    setError(undefined);
    try {
      await queueNativeDelivery(id, {
        ...scope,
        project_id: projectId,
        wp_id: workPackageId,
        reason: reason.trim(),
        requirement_hash: review.requirement_hash,
        native_intake: review.native_intake,
      });
      setQueued((previous) => new Map(previous).set(id, workPackageId));
    } catch {
      setReview(undefined);
      setError("handoffFailed");
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  return (
    <div aria-busy={pending} className="space-y-3">
      <div className="space-y-2">
        <Label htmlFor={`${fields}-requirement`}>{t("requirement")}</Label>
        <select id={`${fields}-requirement`}
          className="w-full rounded-md border bg-background px-2 py-1.5 text-sm focus-visible:outline-ring"
          value={id} disabled={pending}
          onChange={(event) => {
            setId(event.target.value);
            setReview(undefined);
            setError(undefined);
            setProject("");
            setWorkPackage("");
            setReason("");
          }}>
          {requirementIds.map((value) => <option key={value} value={value}>{value}</option>)}
        </select>
        <Button type="button" size="sm" variant="outline" disabled={pending || Boolean(parentWpId)}
          onClick={() => void loadReview()}>{t("loadReview")}</Button>
      </div>
      {error && <p role="alert" className="text-sm text-destructive">{t(error)}</p>}
      {parentWpId ? (
        <>
          <p role="status" className="text-sm">{t("queued")}</p>
          <ParentDeliveryReview key={`${id}:${parentWpId}`}
            scope={{ ...scope, intake_run_id: binding.control_plane_run_id, parent_wp_id: parentWpId }}
            onSelectEvidence={onSelectEvidence} />
        </>
      ) : review && (
        <div className="space-y-3">
          <div className="space-y-1">
            <h4 className="break-words text-sm font-medium">{review.title}</h4>
            <p className="whitespace-pre-wrap break-words text-sm text-muted-foreground">{review.description}</p>
            <StatusBadge status={review.status} />
            {review.confirmed_by && (
              <p className="text-xs text-muted-foreground">
                {requirements("confirmedBy")}: {review.confirmed_by}
              </p>
            )}
          </div>
          {confirmed ? (
            <form className="space-y-2" onSubmit={(event) => void handoff(event)}>
              <div className="grid gap-2 sm:grid-cols-2">
                <div className="space-y-1">
                  <Label htmlFor={`${fields}-project`}>{t("projectId")}</Label>
                  <Input ref={projectField} id={`${fields}-project`} type="number" min={1} step={1} required
                    value={project} disabled={pending} onChange={(event) => setProject(event.target.value)} />
                </div>
                <div className="space-y-1">
                  <Label htmlFor={`${fields}-work`}>{t("workPackageId")}</Label>
                  <Input id={`${fields}-work`} type="number" min={1} step={1} required
                    value={workPackage} disabled={pending} onChange={(event) => setWorkPackage(event.target.value)} />
                </div>
              </div>
              <Label htmlFor={`${fields}-reason`}>{t("reviewReason")}</Label>
              <Textarea id={`${fields}-reason`} required maxLength={2000} rows={2}
                value={reason} disabled={pending} onChange={(event) => setReason(event.target.value)} />
              <Button type="submit" size="sm" disabled={pending || !canQueue}>{t("queueHandoff")}</Button>
            </form>
          ) : (
            <div className="space-y-1">
              <p className="text-sm text-muted-foreground">{t("confirmationRequired")}</p>
              {canConfirm && (
                <Dialog open={confirmationOpen} onOpenChange={setConfirmationOpen}>
                  <DialogTrigger asChild>
                    <Button type="button" size="sm" variant="outline" disabled={pending}>
                      {requirements("confirmTitle")}
                    </Button>
                  </DialogTrigger>
                  <DialogContent>
                    <DialogHeader>
                      <DialogTitle>{requirements("confirmTitle")}</DialogTitle>
                      <DialogDescription>{requirements("confirmMessage")}</DialogDescription>
                    </DialogHeader>
                    <p className="break-words text-sm font-medium">{review.title}</p>
                    <DialogFooter>
                      <Button type="button" variant="outline" disabled={pending}
                        onClick={() => setConfirmationOpen(false)}>{common("cancel")}</Button>
                      <Button type="button" disabled={pending}
                        onClick={() => void confirm()}>{common("confirm")}</Button>
                    </DialogFooter>
                  </DialogContent>
                </Dialog>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
