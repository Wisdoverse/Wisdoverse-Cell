"use client";

import { useId, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { notFound, useSearchParams } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { toast } from "sonner";
import {
  AlertCircle,
  Archive,
  Check,
  CheckCircle2,
  CircleDollarSign,
  FileText,
  GitBranch,
  Loader2,
  PanelRightOpen,
  Pause,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Workflow,
  X,
} from "lucide-react";

import {
  ExecutorEvidenceCard,
  inspectArtifactOutcome,
  isPendingExecutionApproval,
  isWorkItemClosedForOutcome,
  NativeWbsReviewCard,
  readNativeWbsReview,
  readScheduledWakeupReview,
  ScheduledWakeupReviewCard,
  readApprovedWork,
  selectWorkItemExecutionReview,
  type ApprovedWork,
  SyntheticOperatingReportCard,
  type ControlPlaneAgentRun,
  type ControlPlaneApproval,
  type ControlPlaneArtifact,
  type ControlPlaneBudgetPolicy,
  type ControlPlaneBudgetPolicyUpdateRequest,
  type ControlPlaneDecision,
  type ControlPlaneEvolutionProposal,
  type ControlPlaneGoal,
  type ControlPlaneTimelineItem,
  WORK_ACTIVITY_LIMIT,
  WorkItemApprovalDetails,
  type ControlPlaneWorkItem,
  type BudgetPeriod,
  type BudgetPolicyStatus,
  type BudgetScope,
  type WorkItemPriority,
  type WorkItemStatus,
} from "@/entities/control-plane";
import { ArtifactReviewActions, isWorkItemApprovalOwnerConflict, useControlPlaneWorkbench, type ControlPlaneWorkbenchState } from "@/features/control-plane-operations";
import { EvolutionEvaluationReleasePanel } from "@/features/evolution-operations";
import { ExecutionControlsPanel } from "@/features/execution-controls";
import { NativeRequirementIntake, ParentDeliveryReview } from "@/features/native-requirement-intake";
import { formatCost } from "./format-cost";
import { OperatingMetricsPanel } from "./operating-metrics-panel";
import { getWorkActivityEntry } from "./work-activity";
import { EmptyState } from "@/shared/ui/empty-state";
import { Badge } from "@/shared/ui/badge";
import { Button } from "@/shared/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/shared/ui/dialog";
import { Input } from "@/shared/ui/input";
import { Label } from "@/shared/ui/label";
import { Skeleton } from "@/shared/ui/skeleton";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/shared/ui/select";
import {
  Tabs,
  TabsContent,
  TabsList,
  TabsTrigger,
} from "@/shared/ui/tabs";
import { Textarea } from "@/shared/ui/textarea";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/shared/ui/table";
import { ApiClientError } from "@/lib/api/client";
import { cn } from "@/lib/utils";

type Workbench = ControlPlaneWorkbenchState;

const priorityClass: Record<WorkItemPriority, string> = {
  low: "border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-900/70 dark:bg-emerald-950/30 dark:text-emerald-300",
  medium:
    "border-sky-200 bg-sky-50 text-sky-700 dark:border-sky-900/70 dark:bg-sky-950/30 dark:text-sky-300",
  high: "border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-900/70 dark:bg-amber-950/30 dark:text-amber-300",
  critical:
    "border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-900/70 dark:bg-rose-950/30 dark:text-rose-300",
};

const statusClass: Record<string, string> = {
  active: "border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-900/70 dark:bg-emerald-950/30 dark:text-emerald-300",
  approved:
    "border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-900/70 dark:bg-emerald-950/30 dark:text-emerald-300",
  running:
    "border-sky-200 bg-sky-50 text-sky-700 dark:border-sky-900/70 dark:bg-sky-950/30 dark:text-sky-300",
  succeeded:
    "border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-900/70 dark:bg-emerald-950/30 dark:text-emerald-300",
  completed:
    "border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-900/70 dark:bg-emerald-950/30 dark:text-emerald-300",
  proposed:
    "border-violet-200 bg-violet-50 text-violet-700 dark:border-violet-900/70 dark:bg-violet-950/30 dark:text-violet-300",
  pending:
    "border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-900/70 dark:bg-amber-950/30 dark:text-amber-300",
  shadow:
    "border-sky-200 bg-sky-50 text-sky-700 dark:border-sky-900/70 dark:bg-sky-950/30 dark:text-sky-300",
  canary:
    "border-indigo-200 bg-indigo-50 text-indigo-700 dark:border-indigo-900/70 dark:bg-indigo-950/30 dark:text-indigo-300",
  awaiting_approval:
    "border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-900/70 dark:bg-amber-950/30 dark:text-amber-300",
  blocked:
    "border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-900/70 dark:bg-rose-950/30 dark:text-rose-300",
  failed:
    "border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-900/70 dark:bg-rose-950/30 dark:text-rose-300",
  rejected:
    "border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-900/70 dark:bg-rose-950/30 dark:text-rose-300",
  rolled_back:
    "border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-900/70 dark:bg-rose-950/30 dark:text-rose-300",
  cancelled:
    "border-zinc-200 bg-zinc-50 text-zinc-600 dark:border-zinc-800 dark:bg-zinc-900/50 dark:text-zinc-300",
  draft:
    "border-zinc-200 bg-zinc-50 text-zinc-600 dark:border-zinc-800 dark:bg-zinc-900/50 dark:text-zinc-300",
};

const timelineAccentClass: Record<string, string> = {
  agent_run: "bg-sky-500",
  decision: "bg-violet-500",
  artifact: "bg-cyan-500",
  approval: "bg-amber-500",
  budget_usage: "bg-emerald-500",
  audit_event: "bg-zinc-400",
};

const budgetScopes: BudgetScope[] = ["company", "goal", "agent", "work_item"];
const budgetPeriods: BudgetPeriod[] = ["daily", "monthly", "quarterly", "total"];
const budgetStatuses: BudgetPolicyStatus[] = ["active", "paused", "archived"];
const workItemStatuses: WorkItemStatus[] = [
  "queued",
  "ready",
  "running",
  "blocked",
  "awaiting_approval",
  "completed",
  "failed",
  "cancelled",
];

function getString(
  data: Record<string, unknown>,
  keys: string[],
  fallback: string,
): string {
  for (const key of keys) {
    const value = data[key];
    if (typeof value === "string" && value.trim()) return value;
  }
  return fallback;
}

function formatPercent(value: number): string {
  return `${Math.round(value * 100)}%`;
}

function parseModelAllowlist(value: string): string[] {
  return value
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

function createDateFormatter(locale: string) {
  let formatter: Intl.DateTimeFormat | undefined;
  return (value: string | null | undefined): string => {
    if (!value) return "-";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    formatter ??= new Intl.DateTimeFormat(locale, {
      month: "short",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
    return formatter.format(date);
  };
}

function formatDate(value: string | null | undefined, locale: string): string {
  return createDateFormatter(locale)(value);
}

function StatusBadge({ value }: { value: string }) {
  const t = useTranslations("controlPlane");

  return (
    <Badge
      variant="outline"
      className={cn(
        "h-6 rounded-md px-2 text-[11px] font-medium capitalize",
        statusClass[value] ??
          "border-zinc-200 bg-zinc-50 text-zinc-600 dark:border-zinc-800 dark:bg-zinc-900/50 dark:text-zinc-300",
      )}
    >
      {t(`statusLabels.${value}`)}
    </Badge>
  );
}

function WorkPriorityBadge({ priority }: { priority: WorkItemPriority }) {
  const t = useTranslations("controlPlane");

  return (
    <Badge
      variant="outline"
      className={cn(
        "h-6 rounded-md px-2 text-[11px] font-medium capitalize",
        priorityClass[priority],
      )}
    >
      {t(`priorityLabels.${priority}`)}
    </Badge>
  );
}

function progressValue(goal: ControlPlaneGoal): number | undefined {
  if (
    goal.current_value == null ||
    goal.target_value == null ||
    goal.target_value <= 0
  ) {
    return undefined;
  }
  return Math.max(
    0,
    Math.min(100, (goal.current_value / goal.target_value) * 100),
  );
}

function SummaryMetric({
  label,
  value,
  qualifier,
  icon: Icon,
}: {
  label: string;
  value: string | number;
  qualifier?: string;
  icon: typeof Workflow;
}) {
  return (
    <div className="flex min-h-20 items-center justify-between gap-2 rounded-lg border border-white/70 bg-white/70 px-4 py-2 shadow-[0_1px_2px_rgba(15,23,42,0.04)] backdrop-blur-xl dark:border-white/10 dark:bg-zinc-950/50">
      <div>
        <div className="text-[1.65rem] font-semibold leading-none tracking-normal tabular-nums">
          {value}
        </div>
        <div className="mt-2 text-[11px] font-medium uppercase text-muted-foreground">
          {label}
        </div>
        {qualifier && (
          <div className="text-xs text-muted-foreground">{qualifier}</div>
        )}
      </div>
      <div className="flex size-9 shrink-0 items-center justify-center rounded-lg border border-zinc-200/70 bg-white/80 text-zinc-600 dark:border-white/10 dark:bg-white/5 dark:text-zinc-300">
        <Icon className="size-4" />
      </div>
    </div>
  );
}

function ColumnShell({
  title,
  icon: Icon,
  action,
  children,
  className,
}: {
  title: string;
  icon: typeof Workflow;
  action?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section
      className={cn(
        "min-h-[560px] overflow-hidden rounded-lg border border-white/70 bg-white/80 shadow-[0_18px_50px_rgba(15,23,42,0.08)] backdrop-blur-xl dark:border-white/10 dark:bg-zinc-950/50 dark:shadow-none",
        className,
      )}
    >
      <div className="flex h-[3.25rem] items-center justify-between border-b border-zinc-200/70 px-4 dark:border-white/10">
        <div className="flex items-center gap-2">
          <div className="flex size-7 items-center justify-center rounded-md bg-zinc-950 text-white dark:bg-white dark:text-zinc-950">
            <Icon className="size-3.5" />
          </div>
          <h2 className="text-sm font-semibold">{title}</h2>
        </div>
        {action}
      </div>
      <div className="h-[calc(100%-3.25rem)] overflow-y-auto p-3">{children}</div>
    </section>
  );
}

function CreateGoalOrWorkItemDialog({
  workbench,
  kind,
}: {
  workbench: Workbench;
  kind: "goal" | "work";
}) {
  const t = useTranslations("controlPlane");
  const tExecutionPolicy = useTranslations("executionPolicy");
  const isWorkItem = kind === "work";
  const defaultOwner = isWorkItem ? "dev-agent" : "pjm-agent";
  const dialogTitle = t(isWorkItem ? "newWorkItem" : "newGoal");
  const fieldPrefix = `control-plane-${kind}`;
  const [open, setOpen] = useState(false);
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [ownerAgentId, setOwnerAgentId] = useState(defaultOwner);
  const [approvalRequired, setApprovalRequired] = useState(false);
  const [createState, setCreateState] = useState<"pending" | "rejected" | "unconfirmed">();
  const createStateRef = useRef<typeof createState>(undefined);
  const isCreating = createState === "pending" || (
    (isWorkItem ? workbench.workItemActionId : workbench.goalActionId) === "create"
  );
  const cleanedTitle = title.trim();
  const cannotCreate = isCreating || (isWorkItem && !workbench.selectedGoal);
  const draftLocked = cannotCreate || createState === "unconfirmed";

  function updateCreateState(state: typeof createState) {
    // Another submit or close can arrive before React renders the new state.
    createStateRef.current = state;
    setCreateState(state);
  }

  function resetDraft() {
    setTitle("");
    setDescription("");
    setOwnerAgentId(defaultOwner);
    setApprovalRequired(false);
    updateCreateState(undefined);
  }

  function changeOpen(nextOpen: boolean) {
    if (isCreating || createStateRef.current === "pending") return;
    if (nextOpen && isWorkItem) workbench.pinActiveGoal();
    if (!nextOpen && createStateRef.current === "unconfirmed") resetDraft();
    setOpen(nextOpen);
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!cleanedTitle || draftLocked || createStateRef.current === "pending" || createStateRef.current === "unconfirmed") return;
    updateCreateState("pending");
    const payload = {
      title: cleanedTitle,
      description: description.trim(),
      owner_agent_id: ownerAgentId.trim() || undefined,
    };
    try {
      if (isWorkItem) {
        await workbench.createWorkItem({
          ...payload,
          ...(approvalRequired && { approval_required: true }),
        });
      } else {
        await workbench.createGoal(payload);
      }
    } catch (error) {
      const rejected = error instanceof ApiClientError && error.status >= 400 && error.status < 500 && error.status !== 408;
      updateCreateState(rejected ? "rejected" : "unconfirmed");
      return;
    }
    toast.success(t(isWorkItem ? "workCreated" : "goalCreated"));
    resetDraft();
    setOpen(false);
  }

  return (
    <Dialog open={open} onOpenChange={changeOpen}>
      <DialogTrigger asChild>
        <Button variant="outline" size="xs" disabled={cannotCreate}>
          <Plus className="size-3.5" />
          {dialogTitle}
        </Button>
      </DialogTrigger>
      <DialogContent showCloseButton={!isCreating}>
        <DialogHeader>
          <DialogTitle>{dialogTitle}</DialogTitle>
        </DialogHeader>
        <form className="space-y-4" onSubmit={(event) => void submit(event)}>
          <div className="space-y-2">
            <Label htmlFor={`${fieldPrefix}-title`}>
              {t(isWorkItem ? "workItemTitle" : "goalTitle")}
            </Label>
            <Input
              id={`${fieldPrefix}-title`}
              value={title}
              onChange={(event) => setTitle(event.target.value)}
              disabled={draftLocked}
              required
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor={`${fieldPrefix}-description`}>
              {t("description")}
            </Label>
            <Textarea
              id={`${fieldPrefix}-description`}
              value={description}
              onChange={(event) => setDescription(event.target.value)}
              disabled={draftLocked}
              rows={3}
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor={`${fieldPrefix}-owner`}>{t("ownerAgent")}</Label>
            <Input
              id={`${fieldPrefix}-owner`}
              value={ownerAgentId}
              onChange={(event) => setOwnerAgentId(event.target.value)}
              disabled={draftLocked}
            />
          </div>
          {isWorkItem && (
            <label className="flex items-start gap-2 text-sm font-medium">
              <input
                className="mt-0.5"
                type="checkbox"
                checked={approvalRequired}
                onChange={(event) => setApprovalRequired(event.target.checked)}
                disabled={draftLocked}
              />
              {tExecutionPolicy("approvalRequired")}
            </label>
          )}
          {(createState === "rejected" || createState === "unconfirmed") && (
            <p role="alert" className="text-sm text-destructive">
              {t(createState === "rejected" ? "createRejected" : "createUnconfirmed")}
            </p>
          )}
          <DialogFooter>
            <Button type="submit" disabled={draftLocked || !cleanedTitle}>
              {isCreating ? (
                <Loader2 className="size-4 animate-spin" />
              ) : (
                <Plus className="size-4" />
              )}
              {isCreating ? t("creating") : t("create")}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function UpdateWorkItemDialog({ workbench }: { workbench: Workbench }) {
  const t = useTranslations("controlPlane");
  const [open, setOpen] = useState(false);
  const [saveState, setSaveState] = useState<"saving" | "failed">();
  const selectedWorkItem = workbench.selectedWorkItem;
  const currentStatus = selectedWorkItem?.status ?? "ready";
  const [status, setStatus] = useState<WorkItemStatus>(currentStatus);
  const [ownerAgentId, setOwnerAgentId] = useState(selectedWorkItem?.owner_agent_id ?? "");
  const allowedTargets = workbench.workItemStatusTransitions?.[currentStatus] ?? workItemStatuses;
  const statusOptions = workItemStatuses.filter(
    (option) => option === currentStatus || (option !== "completed" && allowedTargets.includes(option)),
  );
  const ownerAgent = ownerAgentId.trim();
  const isClearingOwner = Boolean(selectedWorkItem?.owner_agent_id && !ownerAgent);
  const isSaving = saveState === "saving" || (
    selectedWorkItem != null && (
      workbench.workItemActionId === selectedWorkItem.work_item_id ||
      workbench.workItemAction === selectedWorkItem.work_item_id
    )
  );
  const isSaveDisabled = !selectedWorkItem || isSaving || isClearingOwner || !statusOptions.includes(status);

  function resetForm(workItem: ControlPlaneWorkItem | undefined) {
    setSaveState(undefined);
    setStatus(workItem?.status ?? "ready");
    setOwnerAgentId(workItem?.owner_agent_id ?? "");
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (isSaveDisabled) return;
    const newOwner = ownerAgent !== selectedWorkItem.owner_agent_id ? ownerAgent : "";
    setSaveState("saving");
    try {
      if (status !== selectedWorkItem.status) {
        await workbench.updateWorkItemStatus(selectedWorkItem.work_item_id, {
          company_id: selectedWorkItem.company_id,
          status,
          ...(newOwner ? { owner_agent_id: newOwner } : {}),
        });
      } else if (newOwner) {
        await workbench.reassignWorkItem(selectedWorkItem.work_item_id, {
          company_id: selectedWorkItem.company_id,
          owner_agent_id: newOwner,
          actor_id: "human:operator",
        });
      }
    } catch {
      setSaveState("failed");
      return;
    }
    setSaveState(undefined);
    setOpen(false);
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (nextOpen) resetForm(selectedWorkItem);
        setOpen(nextOpen);
      }}
    >
      <DialogTrigger asChild>
        <Button variant="outline" size="xs" disabled={!selectedWorkItem}>
          <Pencil className="size-3.5" />
          {t("editWorkItem")}
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{t("editWorkItem")}</DialogTitle>
        </DialogHeader>
        <form className="space-y-4" onSubmit={(event) => void submit(event)}>
          <div className="space-y-2">
            <Label htmlFor="control-plane-work-status">{t("workStatus")}</Label>
            <PolicySelect
              id="control-plane-work-status"
              value={status}
              values={statusOptions}
              onChange={setStatus}
              labelForValue={(value) => t(`statusLabels.${value}`)}
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="control-plane-work-update-owner">
              {t("ownerAgent")}
            </Label>
            <Input
              id="control-plane-work-update-owner"
              value={ownerAgentId}
              required={Boolean(selectedWorkItem?.owner_agent_id)}
              onChange={(event) => setOwnerAgentId(event.target.value)}
            />
          </div>
          {saveState === "failed" && (
            <p role="alert" className="text-sm text-destructive">{t("workItemSaveFailed")}</p>
          )}
          <DialogFooter>
            <Button type="submit" disabled={isSaveDisabled}>
              {isSaving ? (
                <Loader2 className="size-4 animate-spin" />
              ) : (
                <Check className="size-4" />
              )}
              {isSaving ? t("saving") : t("save")}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function PolicySelect<T extends string>({
  id,
  value,
  values,
  onChange,
  labelForValue,
  disabled,
}: {
  id: string;
  value: T;
  values: T[];
  onChange: (value: T) => void;
  labelForValue?: (value: T) => string;
  disabled?: boolean;
}) {
  return (
    <Select value={value} onValueChange={(next) => onChange(next as T)} disabled={disabled}>
      <SelectTrigger id={id} className="w-full">
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {values.map((item) => (
          <SelectItem key={item} value={item}>
            {labelForValue ? labelForValue(item) : item.replaceAll("_", " ")}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

function useBudgetPolicyInput<Value>(
  current: Value,
  format: (value: Value) => string,
  parse: (text: string) => Value,
  equal: (left: Value, right: Value) => boolean = Object.is,
) {
  const [draft, setDraft] = useState<{ text: string; value: Value; changed: boolean }>();
  const showDraft = draft && (draft.changed || equal(draft.value, current));
  return {
    text: showDraft ? draft.text : format(current),
    value: draft?.changed ? draft.value : current,
    change: draft?.changed && !equal(draft.value, current) ? draft.value : undefined,
    setText(text: string) {
      const value = parse(text);
      setDraft({ text, value, changed: !equal(value, current) });
    },
    reset() {
      setDraft(undefined);
    },
  };
}

function BudgetPolicyDialog({
  workbench,
  policy,
}: {
  workbench: Workbench;
  policy?: ControlPlaneBudgetPolicy;
}) {
  const t = useTranslations("controlPlane");
  const tc = useTranslations("common");
  const dialogTitle = t(policy ? "editBudgetPolicy" : "newBudgetPolicy");
  const TriggerIcon = policy ? Pencil : Plus;
  const SubmitIcon = policy ? Check : Plus;
  const [open, setOpen] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const savePending = useRef(false);
  const [scope, setScope] = useState<BudgetScope>("agent");
  const [scopeId, setScopeId] = useState("dev-agent");
  const [period, setPeriod] = useState<BudgetPeriod>("daily");
  const [statusDraft, setStatusDraft] = useState<BudgetPolicyStatus>();
  const status = statusDraft ?? policy?.status ?? "active";
  const limitUsd = useBudgetPolicyInput(policy?.limit_usd ?? 10, String, Number);
  const warningThreshold = useBudgetPolicyInput(policy?.warning_threshold ?? 0.8, String, Number);
  const modelAllowlist = useBudgetPolicyInput(
    policy?.model_allowlist ?? [],
    (models) => models.join(", "),
    parseModelAllowlist,
    (left, right) =>
      left.length === right.length && left.every((model, index) => model === right[index]),
  );
  const isSubmitting = isSaving || workbench.budgetPolicyActionId === (policy?.budget_id ?? "create");
  const isEditorLocked = policy !== undefined && isSubmitting;
  const scopeNeedsId = !policy && scope !== "company";
  const parsedLimit = limitUsd.value;
  const parsedThreshold = warningThreshold.value;
  const isInvalid =
    !Number.isFinite(parsedLimit) ||
    parsedLimit <= 0 ||
    !Number.isFinite(parsedThreshold) ||
    parsedThreshold <= 0 ||
    parsedThreshold > 1 ||
    (scopeNeedsId && !scopeId.trim());

  const update: ControlPlaneBudgetPolicyUpdateRequest = {};
  if (policy) {
    if (statusDraft && statusDraft !== policy.status) update.status = statusDraft;
    if (limitUsd.change !== undefined) update.limit_usd = limitUsd.change;
    if (warningThreshold.change !== undefined) update.warning_threshold = warningThreshold.change;
    if (modelAllowlist.change !== undefined) update.model_allowlist = modelAllowlist.change;
  }
  const isSubmitDisabled =
    isSubmitting || isInvalid || (policy !== undefined && Object.keys(update).length === 0);

  function resetBudgetFields() {
    setStatusDraft(undefined);
    limitUsd.reset();
    warningThreshold.reset();
    modelAllowlist.reset();
  }

  function changeOpen(nextOpen: boolean) {
    if (!nextOpen && policy) {
      if (isEditorLocked || savePending.current) return;
      resetBudgetFields();
    }
    setOpen(nextOpen);
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (isSubmitDisabled || savePending.current) return;
    if (policy) {
      savePending.current = true;
      setIsSaving(true);
    }
    try {
      if (policy) {
        await workbench.updateBudgetPolicy(policy.budget_id, update);
      } else {
        await workbench.createBudgetPolicy({
          scope,
          scope_id: scopeNeedsId ? scopeId.trim() : undefined,
          period,
          status,
          limit_usd: parsedLimit,
          warning_threshold: parsedThreshold,
          model_allowlist: modelAllowlist.value,
        });
      }
    } catch {
      toast.error(tc("error"));
      return;
    } finally {
      if (policy) {
        savePending.current = false;
        setIsSaving(false);
      }
    }
    if (!policy) {
      setScope("agent");
      setScopeId("dev-agent");
      setPeriod("daily");
    }
    resetBudgetFields();
    setOpen(false);
  }

  function fieldId(field: string) {
    return policy
      ? `control-plane-budget-edit-${field}-${policy.budget_id}`
      : `control-plane-budget-${field}`;
  }

  const modelsField = (
    <div className="space-y-2">
      <Label htmlFor={fieldId("models")}>
        {t("modelAllowlist")}
      </Label>
      <Input
        id={fieldId("models")}
        value={modelAllowlist.text}
        onChange={(event) => modelAllowlist.setText(event.target.value)}
      />
    </div>
  );

  return (
    <Dialog open={open} onOpenChange={changeOpen}>
      <DialogTrigger asChild>
        <Button variant="outline" size="xs">
          <TriggerIcon className={policy ? "size-3" : "size-3.5"} />
          {policy ? t("edit") : dialogTitle}
        </Button>
      </DialogTrigger>
      <DialogContent className="sm:max-w-xl" showCloseButton={!isEditorLocked}>
        <DialogHeader>
          <DialogTitle>{dialogTitle}</DialogTitle>
        </DialogHeader>
        <form className="space-y-4" onSubmit={(event) => void submit(event)}>
          <fieldset className="grid min-w-0 gap-4 sm:grid-cols-2" disabled={isEditorLocked}>
            {!policy && (
              <>
                <div className="space-y-2">
                  <Label htmlFor="control-plane-budget-scope">{t("scope")}</Label>
                  <PolicySelect
                    id="control-plane-budget-scope"
                    value={scope}
                    values={budgetScopes}
                    onChange={(value) => {
                      setScope(value);
                      setScopeId(value === "company" ? "" : scopeId || "dev-agent");
                    }}
                    labelForValue={(value) => t(`scopeLabels.${value}`)}
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="control-plane-budget-period">{t("period")}</Label>
                  <PolicySelect
                    id="control-plane-budget-period"
                    value={period}
                    values={budgetPeriods}
                    onChange={setPeriod}
                    labelForValue={(value) => t(`periodLabels.${value}`)}
                  />
                </div>
              </>
            )}
            <div className="space-y-2">
              <Label htmlFor={fieldId("status")}>{t("status")}</Label>
              <PolicySelect
                id={fieldId("status")}
                value={status}
                values={budgetStatuses}
                disabled={isEditorLocked}
                onChange={(value) => setStatusDraft(value === policy?.status ? undefined : value)}
                labelForValue={(value) => t(`statusLabels.${value}`)}
              />
            </div>
            {!policy && (
              <div className="space-y-2">
                <Label htmlFor="control-plane-budget-scope-id">
                  {t("scopeId")}
                </Label>
                <Input
                  id="control-plane-budget-scope-id"
                  value={scopeId}
                  onChange={(event) => setScopeId(event.target.value)}
                  disabled={!scopeNeedsId}
                  required={scopeNeedsId}
                />
              </div>
            )}
            <div className="space-y-2">
              <Label htmlFor={fieldId("limit")}>
                {t("budgetLimit")}
              </Label>
              <Input
                id={fieldId("limit")}
                type="number"
                min="0"
                step="any"
                value={limitUsd.text}
                onChange={(event) => limitUsd.setText(event.target.value)}
                required
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor={fieldId("threshold")}>
                {t("warningThreshold")}
              </Label>
              <Input
                id={fieldId("threshold")}
                type="number"
                min="0"
                max="1"
                step="any"
                value={warningThreshold.text}
                onChange={(event) => warningThreshold.setText(event.target.value)}
                required
              />
            </div>
            {policy && modelsField}
          </fieldset>
          {!policy && modelsField}
          <DialogFooter>
            <Button type="submit" disabled={isSubmitDisabled}>
              {isSubmitting ? (
                <Loader2 className="size-4 animate-spin" />
              ) : (
                <SubmitIcon className="size-4" />
              )}
              {isSubmitting ? t(policy ? "saving" : "creating") : t(policy ? "save" : "create")}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function BudgetPolicyPanel({ workbench }: { workbench: Workbench }) {
  const t = useTranslations("controlPlane");
  const locale = useLocale();

  return (
    <section className="rounded-lg border border-white/70 bg-white/80 p-4 shadow-[0_18px_50px_rgba(15,23,42,0.08)] backdrop-blur-xl dark:border-white/10 dark:bg-zinc-950/50 dark:shadow-none">
      <div className="mb-3 flex items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-2">
          <div className="flex size-7 items-center justify-center rounded-md bg-zinc-950 text-white dark:bg-white dark:text-zinc-950">
            <CircleDollarSign className="size-3.5" />
          </div>
          <h2 className="truncate text-sm font-semibold">
            {t("budgetPolicies")}
          </h2>
        </div>
        <div className="flex items-center gap-2">
          <Badge variant="outline" className="h-6 rounded-md px-2 text-[11px]">
            {workbench.budgetPolicies.length}
          </Badge>
          <BudgetPolicyDialog workbench={workbench} />
        </div>
      </div>

      {workbench.isBudgetPolicyLoading ? (
        <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-4">
          {Array.from({ length: 4 }).map((_, index) => (
            <Skeleton
              key={index}
              className="h-32 rounded-lg bg-white/60 dark:bg-white/10"
            />
          ))}
        </div>
      ) : workbench.budgetPolicies.length === 0 ? (
        <EmptyState message={t("noBudgetPolicies")} />
      ) : (
        <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-4">
          {workbench.budgetPolicies.map((policy) => (
            <BudgetPolicyItem
              key={policy.budget_id}
              policy={policy}
              locale={locale}
              workbench={workbench}
            />
          ))}
        </div>
      )}
    </section>
  );
}

function BudgetPolicyItem({
  policy,
  locale,
  workbench,
}: {
  policy: ControlPlaneBudgetPolicy;
  locale: string;
  workbench: Workbench;
}) {
  const t = useTranslations("controlPlane");
  const isMutating = workbench.budgetPolicyActionId === policy.budget_id;
  const nextStatus: BudgetPolicyStatus =
    policy.status === "active" ? "paused" : "active";
  const canToggle = policy.status !== "archived";

  return (
    <div className="rounded-lg border border-zinc-200/80 bg-white/75 px-3 py-3 shadow-[0_1px_1px_rgba(15,23,42,0.03)] dark:border-white/10 dark:bg-white/[0.035]">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="truncate text-[13px] font-semibold leading-5">
            {t(`scopeLabels.${policy.scope}`)} / {t(`periodLabels.${policy.period}`)}
          </div>
          <div className="mt-1 truncate text-xs text-muted-foreground">
            {policy.scope_id ?? policy.company_id}
          </div>
        </div>
        <StatusBadge value={policy.status} />
      </div>

      <div className="mt-3 grid gap-2 text-xs text-muted-foreground sm:grid-cols-2">
        <div>
          {t("budgetLimit")}:{" "}
          <span className="font-medium text-foreground">
            {formatCost(policy.limit_usd)}
          </span>
        </div>
        <div className="sm:text-right">
          {t("warning")}:{" "}
          <span className="font-medium text-foreground">
            {formatPercent(policy.warning_threshold)}
          </span>
        </div>
        <div className="min-w-0 truncate sm:col-span-2">
          {policy.model_allowlist.length > 0
            ? policy.model_allowlist.join(", ")
            : t("allModels")}
        </div>
        <div className="sm:col-span-2">
          {t("updated")}: {formatDate(policy.updated_at, locale)}
        </div>
      </div>

      <div className="mt-3 flex flex-wrap justify-end gap-2">
        {canToggle && (
          <Button
            variant="outline"
            size="xs"
            disabled={isMutating}
            onClick={() =>
              void workbench.updateBudgetPolicy(policy.budget_id, {
                status: nextStatus,
              })
            }
          >
            {isMutating ? (
              <Loader2 className="size-3 animate-spin" />
            ) : policy.status === "active" ? (
              <Pause className="size-3" />
            ) : (
              <Play className="size-3" />
            )}
            {policy.status === "active" ? t("pause") : t("activate")}
          </Button>
        )}
        <BudgetPolicyDialog policy={policy} workbench={workbench} />
        {policy.status !== "archived" && (
          <Button
            variant="outline"
            size="xs"
            disabled={isMutating}
            onClick={() =>
              void workbench.updateBudgetPolicy(policy.budget_id, {
                status: "archived",
              })
            }
          >
            {isMutating ? (
              <Loader2 className="size-3 animate-spin" />
            ) : (
              <Archive className="size-3" />
            )}
            {t("archive")}
          </Button>
        )}
      </div>
    </div>
  );
}

function GoalList({ workbench }: { workbench: Workbench }) {
  const t = useTranslations("controlPlane");
  const locale = useLocale();

  if (workbench.isLoading) {
    return <ListSkeleton />;
  }

  if (workbench.goals.length === 0) {
    return <EmptyState message={t("noGoals")} />;
  }

  const formatUpdatedAt = createDateFormatter(locale);

  return (
    <div className="space-y-2">
      {workbench.goals.map((goal) => {
        const isActive = goal.goal_id === workbench.activeGoalId;
        const progress = progressValue(goal);
        return (
          <button
            key={goal.goal_id}
            type="button"
            onClick={() => workbench.selectGoal(goal.goal_id)}
            className={cn(
              "group relative w-full overflow-hidden rounded-lg border border-zinc-200/80 bg-white/70 px-3 py-3 text-left shadow-[0_1px_1px_rgba(15,23,42,0.03)] transition hover:border-zinc-300 hover:bg-white dark:border-white/10 dark:bg-white/[0.035] dark:hover:bg-white/[0.06]",
              isActive &&
                "border-zinc-950 bg-white shadow-[0_12px_32px_rgba(15,23,42,0.10)] dark:border-white/40 dark:bg-white/[0.08]",
            )}
          >
            <span
              className={cn(
                "absolute inset-y-3 left-0 w-1 rounded-r-full bg-zinc-300 transition",
                isActive && "bg-zinc-950 dark:bg-white",
              )}
            />
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <div className="truncate text-[13px] font-semibold leading-5">
                  {goal.title}
                </div>
                <div className="mt-1 text-xs text-muted-foreground">
                  {goal.owner_agent_id ?? goal.owner_user_id ?? goal.goal_id}
                </div>
              </div>
              <StatusBadge value={goal.status} />
            </div>
            <div className="mt-3 flex items-center justify-between text-xs text-muted-foreground">
              <span>{formatUpdatedAt(goal.updated_at)}</span>
              <span className="tabular-nums">
                {goal.current_value ?? 0}/{goal.target_value ?? "-"}
              </span>
            </div>
            {progress != null && (
              <div className="mt-3 h-1.5 overflow-hidden rounded-full bg-zinc-100 dark:bg-white/10">
                <div
                  className="h-full rounded-full bg-zinc-950 transition-all dark:bg-white"
                  style={{ width: `${progress}%` }}
                />
              </div>
            )}
          </button>
        );
      })}
    </div>
  );
}

function WorkQueue({ workbench }: { workbench: Workbench }) {
  const t = useTranslations("controlPlane");
  const locale = useLocale();

  if (workbench.isLoading) {
    return <ListSkeleton />;
  }

  if (workbench.workItems.length === 0) {
    return <EmptyState message={t("noWorkItems")} />;
  }

  const formatUpdatedAt = createDateFormatter(locale);

  return (
    <div className="space-y-2">
      {workbench.workItems.map((workItem) => {
        const isActive = workItem.work_item_id === workbench.activeWorkItemId;
        return (
          <button
            key={workItem.work_item_id}
            type="button"
            onClick={() => workbench.selectWorkItem(workItem.work_item_id)}
            className={cn(
              "group relative w-full overflow-hidden rounded-lg border border-zinc-200/80 bg-white/70 px-3 py-3 text-left shadow-[0_1px_1px_rgba(15,23,42,0.03)] transition hover:border-zinc-300 hover:bg-white dark:border-white/10 dark:bg-white/[0.035] dark:hover:bg-white/[0.06]",
              isActive &&
                "border-zinc-950 bg-white shadow-[0_12px_32px_rgba(15,23,42,0.10)] dark:border-white/40 dark:bg-white/[0.08]",
            )}
          >
            <span
              className={cn(
                "absolute inset-y-3 left-0 w-1 rounded-r-full bg-zinc-300 transition",
                isActive && "bg-zinc-950 dark:bg-white",
              )}
            />
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <div className="truncate text-[13px] font-semibold leading-5">
                  {workItem.title}
                </div>
                <div className="mt-1 text-xs text-muted-foreground">
                  {workItem.owner_agent_id ?? workItem.source}
                </div>
              </div>
              <WorkPriorityBadge priority={workItem.priority} />
            </div>
            <div className="mt-3 flex items-center justify-between text-xs text-muted-foreground">
              <div className="flex items-center gap-2">
                <StatusBadge value={workItem.status} />
                {workItem.approval_required && (
                  <ShieldCheck className="size-3.5 text-amber-600 dark:text-amber-300" />
                )}
              </div>
              <span className="whitespace-nowrap">
                {formatUpdatedAt(workItem.updated_at)}
              </span>
            </div>
          </button>
        );
      })}
    </div>
  );
}

function CloseWorkItem({ item, workbench }: { item: ControlPlaneWorkItem; workbench: Workbench }) {
  const t = useTranslations("controlPlane");
  const [confirmed, setConfirmed] = useState(false);
  const busy = workbench.workItemAction === item.work_item_id;
  const { acceptance_id: receipt, accepted_artifact_id: artifact } = item.metadata;
  const reviewed = workbench.reviewedAcceptance;
  if (reviewed !== undefined && (reviewed?.acceptanceId !== receipt || reviewed?.artifactId !== artifact)) {
    return busy ? null : <p role="alert" className="text-sm text-destructive">{t("acceptanceChanged")}</p>;
  }
  if (typeof receipt !== "string" || !/^\S{1,48}$/.test(receipt) || typeof artifact !== "string" || !artifact.trim()) {
    return null;
  }

  return (
    <>
      {reviewed === undefined && (
        <label className="flex min-w-0 basis-full items-start gap-2 text-sm">
          <input
            className="mt-0.5"
            type="checkbox"
            checked={confirmed}
            disabled={busy}
            onChange={(event) => setConfirmed(event.target.checked)}
          />
          <span className="min-w-0 [overflow-wrap:anywhere]">{t("confirmAcceptance", { receipt, artifact })}</span>
        </label>
      )}
      <Button
        variant="outline"
        size="sm"
        disabled={busy || (reviewed === undefined && !confirmed)}
        onClick={() => void workbench.closeWorkItem(item.work_item_id, {
          company_id: item.company_id,
          actor_id: "human:operator",
          reason: t("acceptedArtifactCloseReason"),
          expected_acceptance_id: receipt,
        }).catch(() => undefined)}
      >
        <Check className="size-4" />{t("closeWork")}
      </Button>
    </>
  );
}

function WorkItemActions({ workbench, openDeliveryEvidence }: { workbench: Workbench; openDeliveryEvidence: (runId: string) => void }) {
  const t = useTranslations("controlPlane");
  const [reason, setReason] = useState("");
  const recoveryNoticeId = useId();
  const item = workbench.selectedWorkItem;
  if (!item) return null;
  const busy = workbench.workItemAction === item.work_item_id;
  const { approvedExecutionKey, approvedWithoutKey, blockedExecutionKeys } =
    selectWorkItemExecutionReview(item, workbench.approvals, workbench.approvedWork);
  const approvalPending = item.status === "awaiting_approval";
  const canRun = item.status === "ready" || item.status === "queued" || (approvalPending && Boolean(approvedExecutionKey));
  const canRetry = item.status === "failed";
  const canBlock = item.status === "queued" || item.status === "ready" || item.status === "running" || approvalPending;
  const actionError = approvalPending && workbench.workItemError === "execution_approval_required"
    ? undefined
    : workbench.workItemError;
  const nativeScope = item.goal_id && workbench.selectedGoal?.goal_id === item.goal_id &&
    workbench.selectedGoal.company_id === item.company_id
    ? { company_id: item.company_id, goal_id: item.goal_id, work_item_id: item.work_item_id }
    : undefined;

  const intakeRunId = item.metadata.native_delivery_intake_run_id;
  const parentWpId = item.metadata.native_delivery_parent_wp_id;
  const parentScope = nativeScope && typeof intakeRunId === "string" &&
    typeof parentWpId === "number" && Number.isSafeInteger(parentWpId) && parentWpId > 0
    ? { ...nativeScope, intake_run_id: intakeRunId, parent_wp_id: parentWpId } : undefined;
  const showIntake = Boolean(nativeScope && item.owner_agent_id === "requirement-manager" && !parentScope);
  const recoveryAction = workbench.unconfirmedWorkRequest;
  const unavailable = workbench.approvedWork && (
    !workbench.approvedWorkCanRun || showIntake || parentScope || (canRetry && !recoveryAction)
  );
  const needsApproval = approvalPending || workbench.workItemError === "execution_approval_required";
  const canRecover = item.status !== "completed" && item.status !== "cancelled" &&
    workbench.workItemError !== "work_item_owner_changed" &&
    (!needsApproval || Boolean(approvedExecutionKey) || workbench.approvedWorkCanRun);
  const showWorkAction = !unavailable && !showIntake && !parentScope && (recoveryAction ? canRecover : canRun || canRetry);
  const isRetry = recoveryAction ? recoveryAction === "retry" : canRetry;
  const WorkActionIcon = recoveryAction ? RefreshCw : Play;

  const submitWorkRequest = () => {
    const payload = { company_id: item.company_id, actor_id: "human:operator" };
    const result = isRetry
      ? workbench.retryWorkItem(item.work_item_id, payload)
      : workbench.runWorkItem(item.work_item_id, payload, approvedExecutionKey);
    void result.catch(() => undefined);
  };

  return (
    <div className="mt-3 space-y-2 rounded-lg border p-3">
      {actionError && (
        <p role="alert" className="text-sm text-destructive">
          {actionError === "work_item_owner_changed" ? t("workOwnerChanged") : actionError}
        </p>
      )}
      {workbench.activeRun?.metadata?.adapter_type === "builtin" && <p className="text-xs text-muted-foreground">{t("builtinRecordedOnly")}</p>}
      <div className="flex flex-wrap gap-2">
        {showWorkAction && (
          <Button
            size="sm"
            disabled={busy}
            aria-describedby={recoveryAction ? recoveryNoticeId : undefined}
            onClick={submitWorkRequest}
          >
            {busy ? <Loader2 aria-hidden className="size-4 animate-spin" /> : <WorkActionIcon aria-hidden className="size-4" />}
            {t(recoveryAction ? "recoverWorkRequest" : isRetry ? "retryWork" : "runWork")}
          </Button>
        )}
        {canBlock && <Button variant="outline" size="sm" disabled={busy || !reason.trim()} onClick={() => void workbench.blockWorkItem(item.work_item_id, { company_id: item.company_id, reason: reason.trim(), actor_id: "human:operator" }).then(() => setReason("")).catch(() => undefined)}>{t("blockWork")}</Button>}
        {!isWorkItemClosedForOutcome(item.status) && (
          <CloseWorkItem
            key={JSON.stringify([item.metadata.acceptance_id, item.metadata.accepted_artifact_id])}
            item={item}
            workbench={workbench}
          />
        )}
      </div>
      {showWorkAction && recoveryAction && (
        <p id={recoveryNoticeId} role="status" className="text-sm text-muted-foreground">{t("recoverWorkRequestNotice")}</p>
      )}
      {canBlock && <Input aria-label={t("actionReason")} value={reason} onChange={(event) => setReason(event.target.value)} placeholder={t("blockReasonPlaceholder")} />}
      {unavailable && !workbench.isEvidenceLoading && <p role="status" className="text-sm text-amber-700">{t("linkedApprovalUnavailable")}</p>}
      {!unavailable && approvalPending && <p role="status" className="text-sm text-amber-700">{approvedExecutionKey ? t("approvedExecutionBound") : approvedWithoutKey ? t("approvedExecutionKeyMissing") : t("approvalRequiredState")}</p>}
      {parentScope && !unavailable && <ParentDeliveryReview key={[parentScope.work_item_id, parentScope.intake_run_id, parentScope.parent_wp_id].join(":")}
        scope={parentScope} onSelectEvidence={openDeliveryEvidence} />}
      {nativeScope && showIntake && !unavailable && (
        <NativeRequirementIntake
          key={JSON.stringify([nativeScope.company_id, nativeScope.goal_id, nativeScope.work_item_id, item.owner_agent_id, item.owner_user_id])}
          scope={nativeScope}
          activeRun={workbench.error ? undefined : workbench.activeRun}
          canRun={canRun || canRetry}
          busy={Boolean(workbench.workItemAction)}
          approvedExecutionKey={approvedExecutionKey}
          blockedExecutionKeys={blockedExecutionKeys}
          onRun={workbench.runWorkItem}
          onSelectRun={workbench.selectRun}
          onSelectEvidence={openDeliveryEvidence}
        />
      )}
    </div>
  );
}

function EvidencePanel({ workbench, tab, onTabChange }: { workbench: Workbench; tab: string; onTabChange: (tab: string) => void }) {
  const t = useTranslations("controlPlane");
  const locale = useLocale();

  if (!workbench.selectedGoal && !workbench.selectedWorkItem) {
    return <EmptyState message={t("noSelection")} />;
  }

  return (
    <Tabs value={tab} onValueChange={onTabChange} className="h-full">
      <div className="rounded-lg border border-zinc-200/80 bg-zinc-50/70 p-3 dark:border-white/10 dark:bg-white/[0.035]">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold">
              {workbench.selectedWorkItem?.title ?? workbench.selectedGoal?.title}
            </div>
            <div className="mt-1 flex min-w-0 flex-wrap items-center gap-2 text-xs text-muted-foreground">
              {workbench.activeRun && <span>{workbench.activeRun.agent_id}</span>}
              {workbench.activeRun && <span>|</span>}
              {workbench.activeRun && (
                <span className="wrap-anywhere font-mono">{workbench.activeRun.run_id}</span>
              )}
            </div>
          </div>
          {workbench.activeRun && <StatusBadge value={workbench.activeRun.status} />}
        </div>
      </div>

      {workbench.activeRun && (
        <ExecutionControlsPanel
          key={`${workbench.activeRun.company_id}:${workbench.activeRun.run_id}`}
          run={workbench.activeRun}
          onRefresh={workbench.refresh}
        />
      )}

      <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
        <TabsList className="max-w-full flex-wrap justify-start rounded-lg bg-zinc-100/80 group-data-[orientation=horizontal]/tabs:h-auto dark:bg-white/10">
          <TabsTrigger value="timeline">{t("timeline")}</TabsTrigger>
          <TabsTrigger value="activity">{t("workActivity")}</TabsTrigger>
          <TabsTrigger value="runs">{t("runs")}</TabsTrigger>
          <TabsTrigger value="approvals">{t("approvals")}</TabsTrigger>
          <TabsTrigger value="decisions">{t("decisions")}</TabsTrigger>
          <TabsTrigger value="artifacts">{t("artifacts")}</TabsTrigger>
        </TabsList>
      </div>

      <TabsContent value="timeline" className="mt-4">
        {workbench.isEvidenceLoading ? (
          <ListSkeleton />
        ) : (
          <TimelineList items={workbench.timeline} locale={locale} />
        )}
      </TabsContent>

      <TabsContent value="activity" className="mt-4 min-w-0" aria-busy={workbench.isWorkActivityLoading}>
        {workbench.workActivityError ? (
          <p role="alert" className="text-sm text-destructive">{t("workActivityError")}</p>
        ) : workbench.isWorkActivityLoading ? (
          <ListSkeleton />
        ) : (
          <div className="space-y-3">
            {workbench.workActivityCost ? (
              <WorkActivityCosts cost={workbench.workActivityCost} locale={locale} />
            ) : workbench.selectedWorkItem && (
              <p className="text-xs text-muted-foreground">{t("workActivityCostUnavailable")}</p>
            )}
            <WorkActivityList items={workbench.workActivity} locale={locale} />
          </div>
        )}
      </TabsContent>

      <TabsContent value="runs" className="mt-4">
        <RunsTable workbench={workbench} locale={locale} />
      </TabsContent>

      <TabsContent value="approvals" className="mt-4">
        <ApprovalList workbench={workbench} locale={locale} />
      </TabsContent>

      <TabsContent value="decisions" className="mt-4">
        <DecisionList decisions={workbench.decisions} locale={locale} />
      </TabsContent>

      <TabsContent value="artifacts" className="mt-4">
        <ArtifactList artifacts={workbench.artifacts} locale={locale} workbench={workbench} />
      </TabsContent>
    </Tabs>
  );
}

function TimelineList({
  items,
  locale,
}: {
  items: ControlPlaneTimelineItem[];
  locale: string;
}) {
  const t = useTranslations("controlPlane");

  if (items.length === 0) {
    return <EmptyState message={t("noTimeline")} />;
  }

  return (
    <div className="relative space-y-2 pl-3">
      <div className="absolute bottom-3 left-[7px] top-3 w-px bg-zinc-200 dark:bg-white/10" />
      {items.map((item, index) => {
        const title = getString(
          item.data,
          ["title", "action", "status", "artifact_type"],
          item.type,
        );
        const subtitle = getString(
          item.data,
          ["run_id", "target_id", "decision_id", "artifact_id", "approval_id"],
          item.type,
        );

        return (
          <div
            key={`${item.type}-${item.at}-${index}`}
            className="relative rounded-lg border border-zinc-200/80 bg-white/75 px-3 py-3 shadow-[0_1px_1px_rgba(15,23,42,0.03)] dark:border-white/10 dark:bg-white/[0.035]"
          >
            <span
              className={cn(
                "absolute -left-[10px] top-4 size-2.5 rounded-full ring-4 ring-white dark:ring-zinc-950",
                timelineAccentClass[item.type] ?? "bg-zinc-400",
              )}
            />
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <div className="truncate text-[13px] font-semibold leading-5">
                  {title}
                </div>
                <div className="mt-1 truncate text-xs text-muted-foreground">
                  {subtitle}
                </div>
              </div>
              <StatusBadge value={item.type} />
            </div>
            <div className="mt-2 text-xs text-muted-foreground">
              {formatDate(item.at, locale)}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function WorkActivityCosts({ cost, locale }: { cost: NonNullable<Workbench["workActivityCost"]>; locale: string }) {
  const t = useTranslations("controlPlane");
  const number = new Intl.NumberFormat(locale);
  const mayBePartial = cost.unmetered_run_count > 0;
  const recordedCost = cost.cost_usd === 0 && mayBePartial
    ? t("workActivityCostUnknown")
    : formatCost(cost.cost_usd, locale);
  const values = [
    { label: t("workActivityRecordedCost"), value: recordedCost },
    { label: t("workActivityRunCount"), value: number.format(cost.run_count) },
    { label: t("workActivityEstimatedRuns"), value: number.format(cost.estimated_run_count) },
    { label: t("workActivityUnmeteredRuns"), value: number.format(cost.unmetered_run_count) },
  ];

  return (
    <div className="rounded-lg border border-zinc-200/80 bg-white/75 p-3 dark:border-white/10 dark:bg-white/[0.035]">
      <dl className="grid grid-cols-2 gap-3 text-xs">
        {values.map(({ label, value }) => (
          <div key={label} className="min-w-0">
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="wrap-anywhere text-sm font-semibold tabular-nums">{value}</dd>
          </div>
        ))}
      </dl>
      {cost.run_count > 0 && (
        <p className="mt-2 text-xs text-muted-foreground">{t("workActivityEstimateNote")}</p>
      )}
      {mayBePartial && (
        <p className="mt-1 text-xs text-muted-foreground">{t("workActivityCostPartial")}</p>
      )}
    </div>
  );
}

function WorkActivityList({ items, locale }: { items: ControlPlaneTimelineItem[]; locale: string }) {
  const t = useTranslations("controlPlane");
  const rows = items.flatMap((item) => {
    const entry = getWorkActivityEntry(item);
    return entry ? [{ ...entry, at: item.at }] : [];
  });

  return (
    <div className="space-y-2">
      {items.length >= WORK_ACTIVITY_LIMIT && (
        <p className="text-xs text-muted-foreground">{t("workActivityLimit", { limit: WORK_ACTIVITY_LIMIT })}</p>
      )}
      {rows.length === 0 && <EmptyState message={t("noWorkActivity")} />}
      {rows.map(({ title, status, fields, at }, index) => (
        <article
          key={`${title}-${at}-${index}`}
          className="min-w-0 rounded-lg border border-zinc-200/80 bg-white/75 px-3 py-3 shadow-[0_1px_1px_rgba(15,23,42,0.03)] dark:border-white/10 dark:bg-white/[0.035]"
        >
          <div className="flex flex-wrap items-start justify-between gap-2">
            <h3 className="text-[13px] font-semibold leading-5">{t(title)}</h3>
            {typeof status === "string" && t.has(`statusLabels.${status}`) && <StatusBadge value={status} />}
          </div>
          {Number.isFinite(Date.parse(at)) && (
            <time dateTime={at} className="mt-1 block text-xs text-muted-foreground">{formatDate(at, locale)}</time>
          )}
          <dl className="mt-2 space-y-1 text-xs">
            {fields.map(([label, value]) => typeof value === "string" && value.trim() && (
              <div key={label}>
                <dt className="text-muted-foreground">{t(label)}</dt>
                <dd className="wrap-anywhere font-mono select-text">{value}</dd>
              </div>
            ))}
          </dl>
        </article>
      ))}
    </div>
  );
}

function RunsTable({
  workbench,
  locale,
}: {
  workbench: Workbench;
  locale: string;
}) {
  const t = useTranslations("controlPlane");

  if (workbench.runs.length === 0) {
    return <EmptyState message={t("noRuns")} />;
  }

  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>{t("run")}</TableHead>
          <TableHead>{t("agent")}</TableHead>
          <TableHead>{t("status")}</TableHead>
          <TableHead>{t("storedRunCost")}</TableHead>
          <TableHead>{t("started")}</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {workbench.runs.map((run) => (
          <RunRow
            key={run.run_id}
            run={run}
            isActive={run.run_id === workbench.activeRunId}
            locale={locale}
            onSelect={workbench.selectRun}
          />
        ))}
      </TableBody>
    </Table>
  );
}

function RunRow({
  run,
  isActive,
  locale,
  onSelect,
}: {
  run: ControlPlaneAgentRun;
  isActive: boolean;
  locale: string;
  onSelect: (runId: string) => void;
}) {
  return (
    <TableRow
      data-state={isActive ? "selected" : undefined}
      className="cursor-pointer data-[state=selected]:bg-zinc-950/[0.04] dark:data-[state=selected]:bg-white/[0.08]"
      onClick={() => onSelect(run.run_id)}
    >
      <TableCell className="max-w-40 truncate font-mono text-xs">
        {run.run_id}
      </TableCell>
      <TableCell>{run.agent_id}</TableCell>
      <TableCell>
        <StatusBadge value={run.status} />
      </TableCell>
      <TableCell className="tabular-nums">{formatCost(run.cost_usd)}</TableCell>
      <TableCell>{formatDate(run.started_at, locale)}</TableCell>
    </TableRow>
  );
}

function DecisionList({
  decisions,
  locale,
}: {
  decisions: ControlPlaneDecision[];
  locale: string;
}) {
  const t = useTranslations("controlPlane");

  if (decisions.length === 0) {
    return <EmptyState message={t("noDecisions")} />;
  }

  return (
    <div className="space-y-2">
      {decisions.map((decision) => (
        <div
          key={decision.decision_id}
          className="rounded-lg border border-zinc-200/80 bg-white/75 px-3 py-3 shadow-[0_1px_1px_rgba(15,23,42,0.03)] dark:border-white/10 dark:bg-white/[0.035]"
        >
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0">
              <div className="truncate text-[13px] font-semibold leading-5">
                {decision.title}
              </div>
              <div className="mt-1 line-clamp-2 text-xs text-muted-foreground">
                {decision.rationale}
              </div>
            </div>
            <StatusBadge value={decision.status} />
          </div>
          <div className="mt-3 flex items-center justify-between text-xs text-muted-foreground">
            <span>{decision.decided_by ?? decision.decision_id}</span>
            <span>{formatDate(decision.updated_at, locale)}</span>
          </div>
        </div>
      ))}
    </div>
  );
}

function ApprovalList({
  workbench,
  locale,
}: {
  workbench: Workbench;
  locale: string;
}) {
  const t = useTranslations("controlPlane");

  if (workbench.approvals.length === 0) {
    return <EmptyState message={t("noApprovals")} />;
  }

  return (
    <div className="space-y-2">
      {workbench.approvals.map((approval) => (
        <ApprovalItem
          key={approval.approval_id}
          approval={approval}
          locale={locale}
          actionId={workbench.approvalActionId}
          onApprove={workbench.approveApproval}
          onReject={workbench.rejectApproval}
        />
      ))}
    </div>
  );
}

function ApprovalItem({
  approval,
  locale,
  actionId,
  onApprove,
  onReject,
}: {
  approval: ControlPlaneApproval;
  locale: string;
  actionId: string | undefined;
  onApprove: (approvalId: string, reviewedIntentHash?: string) => Promise<void>;
  onReject: (approvalId: string) => Promise<void>;
}) {
  const t = useTranslations("controlPlane");
  const tc = useTranslations("common");
  const ta = useTranslations("approvals");
  const isPending = approval.status === "pending";
  const executionReview = isPendingExecutionApproval(approval);
  const approve = () => void onApprove(approval.approval_id).catch((error: unknown) => toast.error(
    isWorkItemApprovalOwnerConflict(approval, error) ? ta("workItemOwnerChanged") : tc("error"),
  ));
  const reject = () => void onReject(approval.approval_id).catch(() => toast.error(tc("error")));
  const isMutating = actionId === approval.approval_id;

  if (isPending) {
    const nativeReview = readNativeWbsReview(approval);
    const wakeupReview = readScheduledWakeupReview(approval);
    const decision = {
      disabled: isMutating,
      onApprove: (hash: string) => void onApprove(approval.approval_id, hash).catch(() => toast.error(tc("error"))),
      onReject: reject,
    };

    if (nativeReview !== undefined) {
      return <NativeWbsReviewCard approval={approval} review={nativeReview} {...decision} />;
    }
    if (wakeupReview !== undefined) {
      return <ScheduledWakeupReviewCard review={wakeupReview} {...decision} />;
    }
  }

  return (
    <div className="rounded-lg border border-zinc-200/80 bg-white/75 px-3 py-3 shadow-[0_1px_1px_rgba(15,23,42,0.03)] dark:border-white/10 dark:bg-white/[0.035]">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="truncate text-[13px] font-semibold leading-5">
            {approval.proposed_action}
          </div>
          <div className="mt-1 line-clamp-2 text-xs text-muted-foreground">
            {approval.reason}
          </div>
        </div>
        <StatusBadge value={approval.status} />
      </div>

      <div className="mt-3 grid gap-2 text-xs text-muted-foreground sm:grid-cols-2">
        {executionReview ? (
          <div className="sm:col-span-2">
            <WorkItemApprovalDetails approval={approval} />
          </div>
        ) : (
          <div className="min-w-0 truncate">{approval.source_agent_id}</div>
        )}
        <div className="min-w-0 truncate sm:col-start-2 sm:text-right">
          {formatDate(approval.updated_at, locale)}
        </div>
      </div>

      {isPending && (
        <div className="mt-3 flex flex-wrap justify-end gap-2">
          <Button
            variant="outline"
            size="xs"
            disabled={isMutating}
            onClick={reject}
          >
            {isMutating ? (
              <Loader2 className="size-3 animate-spin" />
            ) : (
              <X className="size-3" />
            )}
            {t("reject")}
          </Button>
          <Button
            size="xs"
            disabled={isMutating}
            onClick={approve}
          >
            {isMutating ? (
              <Loader2 className="size-3 animate-spin" />
            ) : (
              <Check className="size-3" />
            )}
            {t("approve")}
          </Button>
        </div>
      )}
    </div>
  );
}

function ArtifactList({
  artifacts,
  locale,
  workbench,
}: {
  artifacts: ControlPlaneArtifact[];
  locale: string;
  workbench: Workbench;
}) {
  const t = useTranslations("controlPlane");
  const { activeRun, selectedWorkItem, runs } = workbench;

  if (artifacts.length === 0) {
    return <EmptyState message={t("noArtifacts")} />;
  }

  return (
    <div className="space-y-2">
      {artifacts.map((artifact) => {
        const { report, executorEvidence, review } = inspectArtifactOutcome(artifact, selectedWorkItem, activeRun, runs[0]?.run_id);
        return (
          <div
            key={JSON.stringify([artifact.company_id, artifact.work_item_id, artifact.run_id, artifact.artifact_id, artifact.content_hash])}
            className="rounded-lg border border-zinc-200/80 bg-white/75 px-3 py-3 shadow-[0_1px_1px_rgba(15,23,42,0.03)] transition hover:border-zinc-300 hover:bg-white dark:border-white/10 dark:bg-white/[0.035] dark:hover:bg-white/[0.06]"
          >
            <a href={artifact.uri} target="_blank" rel="noreferrer" className="block">
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <div className="wrap-anywhere text-[13px] font-semibold leading-5">
                    {artifact.title}
                  </div>
                  <div className="mt-1 truncate text-xs text-muted-foreground">
                    {artifact.uri}
                  </div>
                </div>
                <StatusBadge value={artifact.artifact_type} />
              </div>
              <div className="mt-3 flex flex-wrap items-center justify-between gap-x-3 text-xs text-muted-foreground">
                {artifact.created_by_agent_id && <span className="wrap-anywhere">{artifact.created_by_agent_id}</span>}
                <span className="ml-auto">{formatDate(artifact.created_at, locale)}</span>
              </div>
            </a>
            <dl className="mt-3 space-y-1 text-xs">
              <div>
                <dt className="text-muted-foreground">{t("artifactId")}</dt>
                <dd className="wrap-anywhere font-mono select-text">{artifact.artifact_id}</dd>
              </div>
              {artifact.content_hash && (
                <div>
                  <dt className="text-muted-foreground">{t("contentHash")}</dt>
                  <dd className="wrap-anywhere font-mono select-text">{artifact.content_hash}</dd>
                </div>
              )}
            </dl>
            {report && <SyntheticOperatingReportCard report={report} />}
            {executorEvidence && <ExecutorEvidenceCard evidence={executorEvidence} />}
            {review === "both" && !report && !executorEvidence && !selectedWorkItem?.metadata.native_delivery_run_id && (
              <p className="mt-3 text-xs text-muted-foreground">{t("inspectOriginal")}</p>
            )}
            {review && selectedWorkItem && (
              <ArtifactReviewActions
                artifact={artifact}
                workItemId={selectedWorkItem.work_item_id}
                canAccept={review === "both"}
                busy={workbench.workItemAction === selectedWorkItem.work_item_id}
                onReview={workbench.acceptWorkItemArtifact}
              />
            )}
          </div>
        );
      })}
    </div>
  );
}

function EvolutionProposalPanel({ workbench }: { workbench: Workbench }) {
  const t = useTranslations("controlPlane");
  const locale = useLocale();

  return (
    <section className="rounded-lg border border-white/70 bg-white/80 p-4 shadow-[0_18px_50px_rgba(15,23,42,0.08)] backdrop-blur-xl dark:border-white/10 dark:bg-zinc-950/50 dark:shadow-none">
      <div className="mb-3 flex items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-2">
          <div className="flex size-7 items-center justify-center rounded-md bg-zinc-950 text-white dark:bg-white dark:text-zinc-950">
            <Sparkles className="size-3.5" />
          </div>
          <h2 className="truncate text-sm font-semibold">
            {t("evolutionProposals")}
          </h2>
        </div>
        <Badge variant="outline" className="h-6 rounded-md px-2 text-[11px]">
          {workbench.evolutionProposals.length}
        </Badge>
      </div>

      {workbench.isEvolutionLoading ? (
        <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-3">
          {Array.from({ length: 3 }).map((_, index) => (
            <Skeleton
              key={index}
              className="h-28 rounded-lg bg-white/60 dark:bg-white/10"
            />
          ))}
        </div>
      ) : workbench.evolutionProposals.length === 0 ? (
        <EmptyState message={t("noEvolutionProposals")} />
      ) : (
        <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-3">
          {workbench.evolutionProposals.slice(0, 6).map((proposal) => (
            <EvolutionProposalItem
              key={proposal.proposal_id}
              proposal={proposal}
              locale={locale}
            />
          ))}
        </div>
      )}
    </section>
  );
}

function EvolutionProposalItem({
  proposal,
  locale,
}: {
  proposal: ControlPlaneEvolutionProposal;
  locale: string;
}) {
  const t = useTranslations("controlPlane");

  return (
    <div className="rounded-lg border border-zinc-200/80 bg-white/75 px-3 py-3 shadow-[0_1px_1px_rgba(15,23,42,0.03)] dark:border-white/10 dark:bg-white/[0.035]">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="truncate text-[13px] font-semibold leading-5">
            {proposal.scope}
          </div>
          <div className="mt-1 line-clamp-2 text-xs text-muted-foreground">
            {proposal.expected_benefit}
          </div>
        </div>
        <Badge variant="outline" className="h-6 rounded-md px-2 text-[11px]">
          {proposal.tier}
        </Badge>
      </div>

      <div className="mt-3 flex flex-wrap items-center gap-2">
        <StatusBadge value={proposal.approval_state} />
        <StatusBadge value={proposal.rollout_state} />
      </div>

      <div className="mt-3 grid gap-2 text-xs text-muted-foreground sm:grid-cols-2">
        <div className="min-w-0 truncate">
          {t("tier")}: {proposal.tier}
        </div>
        <div className="min-w-0 truncate sm:text-right">
          {t("updated")}: {formatDate(proposal.updated_at, locale)}
        </div>
      </div>
      <EvolutionEvaluationReleasePanel proposal={proposal} />
    </div>
  );
}

function ListSkeleton() {
  return (
    <div className="space-y-2">
      {Array.from({ length: 4 }).map((_, index) => (
        <Skeleton key={index} className="h-20 rounded-lg bg-white/60 dark:bg-white/10" />
      ))}
    </div>
  );
}

function WorkbenchError({ onRetry }: { onRetry: () => void }) {
  const t = useTranslations("controlPlane");

  return (
    <div className="flex items-center justify-between gap-3 rounded-lg border border-amber-200 bg-amber-50/90 px-4 py-3 text-sm text-amber-900 shadow-[0_10px_30px_rgba(245,158,11,0.10)] dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200">
      <div className="flex items-center gap-2">
        <AlertCircle className="size-4" />
        <span>{t("loadError")}</span>
      </div>
      <Button variant="outline" size="sm" onClick={onRetry}>
        <RefreshCw className="size-4" />
        {t("refresh")}
      </Button>
    </div>
  );
}

export function ControlPlaneWorkbenchPage() {
  const search = useSearchParams();
  if (!search.has("approval_id") && !search.has("goal_id") && !search.has("work_item_id")) {
    return <WorkbenchContent />;
  }
  const single = (key: string) => search.getAll(key).length === 1 ? search.get(key) : undefined;
  const target = readApprovedWork(single("goal_id"), single("work_item_id"), single("approval_id"));
  if (!target) notFound();
  return <WorkbenchContent key={JSON.stringify(target)} approvedWork={target} />;
}

function WorkbenchContent({ approvedWork }: { approvedWork?: ApprovedWork }) {
  const [evidenceTab, setEvidenceTab] = useState("timeline");
  const t = useTranslations("controlPlane");
  const locale = useLocale();
  const workbench = useControlPlaneWorkbench(evidenceTab === "activity", approvedWork);
  const selectedWorkItem = workbench.selectedWorkItem;

  const summary = useMemo(
    () => [
      {
        label: t("goals"),
        value: workbench.summary.goalCount,
        icon: Workflow,
      },
      {
        label: t("openWork"),
        value: workbench.summary.openWorkCount,
        icon: GitBranch,
      },
      {
        label: t("pendingApprovals"),
        value: workbench.summary.pendingApprovalCount,
        icon: ShieldCheck,
      },
      {
        label: t("selectedRunBudgetUsage"),
        value:
          workbench.summary.costUsd === null
            ? t("budgetUsageNoData")
            : formatCost(workbench.summary.costUsd),
        qualifier: [
          workbench.summary.costIsEstimate && t("budgetUsageEstimate"),
          workbench.summary.costMayBePartial && t("budgetUsageMayBePartial"),
        ].filter(Boolean).join(" · "),
        icon: CircleDollarSign,
      },
    ],
    [t, workbench.summary],
  );

  const recentWork = workbench.approvedWork && <a className="text-sm underline" href={`/${locale}/workflows`}>{t("allWork")}</a>;
  if (workbench.approvedWork && (!workbench.selectedGoal || !selectedWorkItem)) {
    return (
      <div className="space-y-4">
        {recentWork}
        {workbench.isLoading ? <ListSkeleton /> : <WorkbenchError onRetry={workbench.refresh} />}
      </div>
    );
  }

  return (
    <div className="-m-6 min-h-[calc(100vh-4rem)] bg-zinc-50 px-4 py-5 sm:px-6 lg:px-8 dark:bg-zinc-950">
      <div className="mx-auto max-w-[1800px] space-y-5">
        <div className="flex flex-col gap-4 rounded-lg border border-white/70 bg-white/80 px-4 py-4 shadow-[0_18px_50px_rgba(15,23,42,0.08)] backdrop-blur-xl sm:px-5 dark:border-white/10 dark:bg-zinc-950/50 dark:shadow-none">
          <div className="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between">
            <div className="min-w-0">
              <div className="mb-2 inline-flex items-center gap-2 rounded-md border border-zinc-200/80 bg-zinc-50 px-2.5 py-1 text-xs font-medium text-zinc-600 dark:border-white/10 dark:bg-white/[0.035] dark:text-zinc-300">
                <Sparkles className="size-3.5" />
                {t("title")}
              </div>
              <h1 className="text-[1.7rem] font-semibold leading-tight tracking-normal text-zinc-950 sm:text-[2rem] dark:text-white">
                {workbench.selectedGoal?.title ?? t("title")}
              </h1>
              <p className="mt-2 max-w-3xl text-sm text-muted-foreground">
                {t("operatorDescription")}
              </p>
              {recentWork}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              {workbench.activeRunId && (
                <div className="hidden items-center gap-2 rounded-md border border-zinc-200/80 bg-zinc-50 px-3 py-2 text-xs text-muted-foreground md:flex dark:border-white/10 dark:bg-white/[0.035]">
                  <PanelRightOpen className="size-3.5" />
                  <span className="font-mono">{workbench.activeRunId}</span>
                </div>
              )}
              <Button variant="outline" size="sm" onClick={workbench.refresh}>
                <RefreshCw className="size-4" />
                {t("refresh")}
              </Button>
            </div>
          </div>

          <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
            {summary.map((item) => (
              <SummaryMetric
                key={item.label}
                label={item.label}
                value={item.value}
                qualifier={item.qualifier}
                icon={item.icon}
              />
            ))}
          </div>
        </div>

        {workbench.error && <WorkbenchError onRetry={workbench.refresh} />}

        <OperatingMetricsPanel
          companyId={workbench.selectedWorkItem?.company_id ?? workbench.selectedGoal?.company_id}
          activeRun={workbench.activeRun}
          onRefresh={workbench.refresh}
        />

        <BudgetPolicyPanel workbench={workbench} />

        <EvolutionProposalPanel workbench={workbench} />

        <div className="grid gap-4 xl:grid-cols-[minmax(260px,0.85fr)_minmax(300px,1.05fr)_minmax(0,1.55fr)]">
          <ColumnShell
            title={t("goals")}
            icon={CheckCircle2}
            action={<CreateGoalOrWorkItemDialog kind="goal" workbench={workbench} />}
          >
            <GoalList workbench={workbench} />
          </ColumnShell>

          <ColumnShell
            title={t("workQueue")}
            icon={GitBranch}
            action={
              <div className="flex items-center gap-2">
                <UpdateWorkItemDialog
                  key={JSON.stringify([
                    selectedWorkItem?.company_id,
                    selectedWorkItem?.work_item_id,
                    selectedWorkItem?.owner_agent_id,
                    selectedWorkItem?.owner_user_id,
                    selectedWorkItem?.status,
                  ])}
                  workbench={workbench}
                />
                <CreateGoalOrWorkItemDialog key={workbench.activeGoalId} kind="work" workbench={workbench} />
              </div>
            }
          >
            <WorkQueue workbench={workbench} />
            <WorkItemActions
              key={JSON.stringify([workbench.selectedWorkItem?.company_id, workbench.selectedWorkItem?.work_item_id])}
              workbench={workbench}
              openDeliveryEvidence={(runId) => {
                workbench.selectRun(runId);
                setEvidenceTab("artifacts");
                workbench.refresh();
              }}
            />
          </ColumnShell>

          <ColumnShell title={t("evidence")} icon={FileText}>
            <EvidencePanel workbench={workbench} tab={evidenceTab} onTabChange={setEvidenceTab} />
          </ColumnShell>
        </div>
      </div>
    </div>
  );
}
