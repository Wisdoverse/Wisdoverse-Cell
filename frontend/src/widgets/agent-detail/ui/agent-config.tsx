"use client";

import { useState, type ReactNode } from "react";
import { Loader2, RotateCcw, Save } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { toast } from "sonner";
import {
  AGENT_REGISTRY,
  AgentDomainBadge,
  updateAgentPromptConfig,
  useAgentPromptConfig,
  type AgentMeta,
  type AgentTabId,
  type ApprovalType,
} from "@/entities/agent";
import { Badge } from "@/shared/ui/badge";
import { Button } from "@/shared/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/shared/ui/card";
import { Label } from "@/shared/ui/label";
import { Textarea } from "@/shared/ui/textarea";

const MAX_PROMPT_LENGTH = 50_000;
const EMPTY_VALUE = "--";

const TAB_LABEL_KEYS: Record<AgentTabId, string> = {
  overview: "tabLabels.overview",
  tasks: "tabLabels.tasks",
  events: "tabLabels.events",
  connections: "tabLabels.connections",
  config: "tabLabels.config",
  logs: "tabLabels.logs",
};

const APPROVAL_TYPE_LABEL_KEYS: Record<ApprovalType, string> = {
  finance: "approvalTypeLabels.finance",
  legal: "approvalTypeLabels.legal",
  technical: "approvalTypeLabels.technical",
  customer: "approvalTypeLabels.customer",
};

const CONTEXT_SOURCE_LABEL_KEYS: Record<string, string> = {
  agentforge: "contextSourceLabels.agentforge",
  control_plane: "contextSourceLabels.controlPlane",
  event_bus: "contextSourceLabels.eventBus",
  feishu: "contextSourceLabels.feishu",
  gitlab: "contextSourceLabels.gitlab",
  manual_upload: "contextSourceLabels.manualUpload",
  openproject: "contextSourceLabels.openProject",
  scratchpad: "contextSourceLabels.scratchpad",
  traces: "contextSourceLabels.traces",
  wecom: "contextSourceLabels.wecom",
};

const ADAPTER_TYPE_LABEL_KEYS: Record<string, string> = {
  builtin: "adapterTypeLabels.builtin",
  http: "adapterTypeLabels.http",
  external_http: "adapterTypeLabels.http",
  openai_assistant: "adapterTypeLabels.openaiAssistant",
};

const WIDGET_LABEL_KEYS: Record<string, string> = {
  "rm-requirements": "widgetLabels.requirements",
  "rm-ingest": "widgetLabels.ingest",
  "rm-questions": "widgetLabels.questions",
};

const AGENT_ROLE_LABEL_KEYS: Record<string, string> = {
  "requirement-agent": "agentRoles.requirement-agent",
  "project-management-agent": "agentRoles.project-management-agent",
  "quality-agent": "agentRoles.quality-agent",
  "development-agent": "agentRoles.development-agent",
  "chat-agent": "agentRoles.chat-agent",
  orchestrator: "agentRoles.orchestrator",
  "sync-capability": "agentRoles.sync-capability",
  "analysis-capability": "agentRoles.analysis-capability",
  "evolution-capability": "agentRoles.evolution-capability",
  "channel-gateway": "agentRoles.channel-gateway",
};

type TranslationFn = (key: string) => string;

function humanizeIdentifier(value: string): string {
  return value
    .replace(/[_-]/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function translateKnownValue(
  value: string,
  labelKeys: Record<string, string>,
  t: TranslationFn,
): string {
  const key = labelKeys[value];
  return key ? t(key) : humanizeIdentifier(value);
}

function formatAgentName(agentId: string): string {
  return AGENT_REGISTRY[agentId]?.name ?? humanizeIdentifier(agentId);
}

function formatUpdatedAt(value: string | null | undefined, locale: string): string | null {
  if (!value) return null;
  return new Intl.DateTimeFormat(locale, {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(new Date(value));
}

function ConfigRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1 sm:flex-row sm:items-start sm:justify-between">
      <dt className="text-muted-foreground shrink-0 text-sm font-medium sm:w-40">{label}</dt>
      <dd className="text-sm">{children}</dd>
    </div>
  );
}

function badgeList<T extends string>(
  values: T[],
  variant: "secondary" | "outline" = "secondary",
  label: (value: T) => string = (value) => value,
) {
  return (
    <div className="flex flex-wrap gap-1">
      {values.map((value) => (
        <Badge key={value} variant={variant}>{label(value)}</Badge>
      ))}
    </div>
  );
}

interface AgentConfigProps {
  agentMeta: AgentMeta;
}

export function AgentConfig({ agentMeta }: AgentConfigProps) {
  const t = useTranslations("agentDetail");
  const ta = useTranslations("agents");
  const locale = useLocale();
  const promptQuery = useAgentPromptConfig(agentMeta.id);
  const [editedPrompt, setEditedPrompt] = useState<string | null>(null);
  const [savingPrompt, setSavingPrompt] = useState(false);
  const savedPrompt = promptQuery.data?.system_prompt ?? "";
  const draftPrompt = editedPrompt ?? savedPrompt;
  const isPromptDirty = draftPrompt !== savedPrompt;
  const isPromptTooLong = draftPrompt.length > MAX_PROMPT_LENGTH;
  const updatedAt = formatUpdatedAt(promptQuery.data?.updated_at, locale);

  async function handlePromptSave() {
    if (!isPromptDirty || isPromptTooLong) return;
    setSavingPrompt(true);
    try {
      const saved = await updateAgentPromptConfig(agentMeta.id, {
        system_prompt: draftPrompt,
        updated_by: "webui",
        metadata: { source: "agent_detail_config_tab" },
      });
      await promptQuery.mutate(saved, { revalidate: false });
      setEditedPrompt(null);
      toast.success(t("promptSaveSuccess"));
    } catch {
      toast.error(t("promptSaveError"));
    } finally {
      setSavingPrompt(false);
    }
  }

  function handlePromptReset() {
    setEditedPrompt(null);
  }

  const emptyValue = <span className="text-muted-foreground">{EMPTY_VALUE}</span>;

  return (
    <Card>
      <CardHeader>
        <CardTitle>{t("config")}</CardTitle>
        <p className="text-muted-foreground text-sm">{t("configDescription")}</p>
      </CardHeader>
      <CardContent className="space-y-6">
        <dl className="space-y-4">
          <ConfigRow label={t("domain")}>
            <AgentDomainBadge domain={agentMeta.domain} />
          </ConfigRow>
          {agentMeta.agentKind && (
            <ConfigRow label={t("agentKind")}>
              <Badge variant="outline" className="rounded-md">{ta(`agentKinds.${agentMeta.agentKind}`)}</Badge>
            </ConfigRow>
          )}
          {agentMeta.interactionMode && (
            <ConfigRow label={t("interactionMode")}>
              <Badge variant="outline" className="rounded-md">{ta(`interactionModes.${agentMeta.interactionMode}`)}</Badge>
            </ConfigRow>
          )}
          {agentMeta.role && (
            <ConfigRow label={t("role")}>{translateKnownValue(agentMeta.role, AGENT_ROLE_LABEL_KEYS, ta)}</ConfigRow>
          )}
          {agentMeta.title && <ConfigRow label={t("titleField")}>{agentMeta.title}</ConfigRow>}
          {agentMeta.capabilities?.length ? (
            <ConfigRow label={t("capabilities")}>{badgeList(agentMeta.capabilities)}</ConfigRow>
          ) : null}
          {agentMeta.contextSources?.length ? (
            <ConfigRow label={t("contextSources")}>
              {badgeList(agentMeta.contextSources, "secondary", (source) =>
                translateKnownValue(source, CONTEXT_SOURCE_LABEL_KEYS, t))}
            </ConfigRow>
          ) : null}
          <ConfigRow label={t("approvalTypes")}>
            {agentMeta.approvalTypes?.length
              ? badgeList(agentMeta.approvalTypes, "secondary", (type) =>
                  translateKnownValue(type, APPROVAL_TYPE_LABEL_KEYS, t))
              : emptyValue}
          </ConfigRow>
          <ConfigRow label={t("upstream")}>
            {agentMeta.upstream.length
              ? badgeList(agentMeta.upstream, "outline", formatAgentName)
              : <span className="text-muted-foreground">{t("noConnections")}</span>}
          </ConfigRow>
          <ConfigRow label={t("downstream")}>
            {agentMeta.downstream.length
              ? badgeList(agentMeta.downstream, "outline", formatAgentName)
              : <span className="text-muted-foreground">{t("noConnections")}</span>}
          </ConfigRow>
        </dl>
        <details className="bg-muted/20 rounded-lg border p-4">
          <summary className="cursor-pointer text-sm font-medium">
            {t("advancedRuntimeDetails")}
          </summary>
          <p className="text-muted-foreground mt-2 text-xs">
            {t("advancedRuntimeDetailsDescription")}
          </p>
          <dl className="mt-4 space-y-4">
            <ConfigRow label={t("agentId")}>
              <code className="bg-muted rounded px-1.5 py-0.5 font-mono text-xs">{agentMeta.id}</code>
            </ConfigRow>
            {agentMeta.adapterType && (
              <ConfigRow label={t("adapterType")}>
                <Badge variant="outline" className="rounded-md">
                  {translateKnownValue(agentMeta.adapterType, ADAPTER_TYPE_LABEL_KEYS, t)}
                </Badge>
              </ConfigRow>
            )}
            {agentMeta.subscribedEvents?.length ? (
              <ConfigRow label={t("subscribedEvents")}>{badgeList(agentMeta.subscribedEvents)}</ConfigRow>
            ) : null}
            {agentMeta.publishedEvents?.length ? (
              <ConfigRow label={t("publishedEvents")}>{badgeList(agentMeta.publishedEvents)}</ConfigRow>
            ) : null}
            <ConfigRow label={t("tabs")}>
              {badgeList(agentMeta.tabs, "secondary", (tab) => t(TAB_LABEL_KEYS[tab]))}
            </ConfigRow>
            <ConfigRow label={t("widgets")}>
              {agentMeta.customWidgets?.length
                ? badgeList(agentMeta.customWidgets, "outline", (widget) =>
                    translateKnownValue(widget, WIDGET_LABEL_KEYS, t))
                : emptyValue}
            </ConfigRow>
          </dl>
        </details>
        <div className="space-y-3 border-t pt-6">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
            <div className="space-y-1">
              <Label htmlFor={`agent-system-prompt-${agentMeta.id}`}>{t("systemPrompt")}</Label>
              <p className="text-muted-foreground text-xs">{t("systemPromptDescription")}</p>
              <div className="text-muted-foreground text-xs">
                {promptQuery.error
                  ? t("promptLoadError")
                  : updatedAt
                    ? `${t("promptUpdatedAt")} ${updatedAt}`
                    : t("promptNotConfigured")}
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={handlePromptReset}
                disabled={!isPromptDirty || savingPrompt}
              >
                <RotateCcw />
                {t("promptReset")}
              </Button>
              <Button
                type="button"
                size="sm"
                onClick={handlePromptSave}
                disabled={
                  !isPromptDirty || isPromptTooLong || savingPrompt || promptQuery.isLoading
                }
              >
                {savingPrompt ? <Loader2 className="animate-spin" /> : <Save />}
                {savingPrompt ? t("promptSaving") : t("promptSave")}
              </Button>
            </div>
          </div>
          <Textarea
            id={`agent-system-prompt-${agentMeta.id}`}
            value={draftPrompt}
            onChange={(event) => setEditedPrompt(event.target.value)}
            maxLength={MAX_PROMPT_LENGTH}
            disabled={promptQuery.isLoading || savingPrompt}
            className="min-h-72 resize-y font-mono text-sm leading-6"
          />
          <div
            className={`text-right text-xs ${
              isPromptTooLong ? "text-destructive" : "text-muted-foreground"
            }`}
          >
            {draftPrompt.length}/{MAX_PROMPT_LENGTH}
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
