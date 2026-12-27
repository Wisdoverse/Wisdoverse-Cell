"use client";

import { FormEvent, useMemo, useState, type ReactNode } from "react";
import { Loader2, Pencil, Save, Settings2, UserPlus } from "lucide-react";
import { useTranslations } from "next-intl";
import { toast } from "sonner";

import {
  AGENT_ROLE_OPTIONS,
  buildAgentAdapterConfig,
  createControlPlaneAgent,
  DOMAIN_LIST,
  getAgentRoleOption,
  getControlPlaneAgent,
  isValidHeartbeatInterval,
  ORGANIZATION_ROLE_TEMPLATES,
  readAgentAdapterFields,
  updateControlPlaneAgent,
  type AgentDomain,
  type AgentInteractionMode,
  type AgentKind,
  type AgentMeta,
  type ControlPlaneAgentDefinition,
} from "@/entities/agent";
import { AgentExecutionPolicyFields } from "@/features/agent-execution-policy";
import { ApiClientError } from "@/lib/api/client";
import { Button } from "@/shared/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/shared/ui/collapsible";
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
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/shared/ui/select";
import { Textarea } from "@/shared/ui/textarea";

interface AgentCreateDialogProps {
  availableAgents: AgentMeta[];
  onCreated?: () => void;
}

interface AgentEditDialogProps {
  agent: ControlPlaneAgentDefinition;
  availableAgents: AgentMeta[];
  onUpdated?: (agent: ControlPlaneAgentDefinition) => void;
}

const AGENT_KIND_OPTIONS = [
  "organization_role",
  "business_runtime_agent",
  "capability_module",
  "integration_gateway",
  "system_worker",
] as const;

const INTERACTION_MODE_OPTIONS = ["direct", "routed", "internal", "none"] as const;
const ADAPTER_TYPES = ["builtin", "codex_local", "claude_local", "process", "http"] as const;
const CONTEXT_SOURCE_OPTIONS = [
  "control_plane",
  "feishu",
  "openproject",
  "gitlab",
  "agentforge",
  "event_bus",
  "scratchpad",
] as const;

const CUSTOM_TEMPLATE_VALUE = "custom";

const CUSTOM_ROLE_VALUE = "__custom_role__";
const ROLE_OPTION_IDS: ReadonlySet<string> = new Set(AGENT_ROLE_OPTIONS.map((option) => option.id));

function FormSection({
  title,
  description,
  children,
}: {
  title: string;
  description?: string;
  children: ReactNode;
}) {
  return (
    <section className="rounded-lg border border-zinc-200/80 p-4 dark:border-white/10">
      <div className="space-y-1">
        <h3 className="text-sm font-semibold">{title}</h3>
        {description && <p className="text-muted-foreground text-xs leading-5">{description}</p>}
      </div>
      <div className="mt-4 grid gap-4 md:grid-cols-2">{children}</div>
    </section>
  );
}

function FieldNote({ children }: { children: ReactNode }) {
  return <p className="text-muted-foreground text-xs leading-5">{children}</p>;
}

function defaultInteractionMode(agentKind: AgentKind): AgentInteractionMode {
  if (agentKind === "organization_role") return "routed";
  if (agentKind === "integration_gateway") return "direct";
  return "internal";
}

function slugify(value: string): string {
  return value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 64);
}

function lines(values: string[]): string {
  return values.join("\n");
}

function parseLines(value: string): string[] {
  return value
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
}

function roleSelectValue(role: string): string {
  return ROLE_OPTION_IDS.has(role) ? role : CUSTOM_ROLE_VALUE;
}

function shouldUseSuggestedTitle(currentTitle: string, currentRole: string) {
  const currentRoleOption = getAgentRoleOption(currentRole);
  return !currentTitle.trim() || currentTitle === currentRoleOption?.title;
}

function createForm() {
  return {
    roleTemplate: CUSTOM_TEMPLATE_VALUE,
    agentId: "",
    displayName: "",
    agentKind: "organization_role" as AgentKind,
    interactionMode: "routed" as AgentInteractionMode,
    role: "engineer",
    title: "",
    domain: "engineering" as AgentDomain,
    reportsTo: "none",
    adapterType: "http",
    permissions: "",
    ...readAgentAdapterFields(),
    path: "/agent/request",
    approvalRequired: false,
    contextSources: "control_plane",
    capabilities: "",
    responsibilities: "",
    subscribedEvents: "",
    publishedEvents: "",
  };
}

function formFromAgent(agent: ControlPlaneAgentDefinition): ReturnType<typeof createForm> {
  return {
    roleTemplate: CUSTOM_TEMPLATE_VALUE,
    agentId: agent.agent_id,
    displayName: agent.display_name,
    agentKind: agent.agent_kind,
    interactionMode: agent.interaction_mode,
    role: agent.role,
    title: agent.title,
    domain: agent.domain as AgentDomain,
    reportsTo: agent.reports_to_agent_id ?? "none",
    adapterType: agent.adapter_type,
    permissions: lines(agent.permissions),
    ...readAgentAdapterFields(agent.adapter_config),
    approvalRequired: agent.escalation_policy.approval_required === true,
    contextSources: lines(agent.context_sources),
    capabilities: lines(agent.capabilities),
    responsibilities: lines(agent.responsibilities),
    subscribedEvents: lines(agent.subscribed_events),
    publishedEvents: lines(agent.published_events),
  };
}

export function AgentCreateDialog(props: AgentCreateDialogProps) {
  return <AgentDefinitionDialog mode="create" {...props} />;
}

export function AgentEditDialog(props: AgentEditDialogProps) {
  return <AgentDefinitionDialog mode="edit" {...props} />;
}

type AgentDefinitionDialogProps =
  | (AgentCreateDialogProps & { mode: "create" })
  | (AgentEditDialogProps & { mode: "edit" });

function AgentDefinitionDialog(props: AgentDefinitionDialogProps) {
  const { availableAgents } = props;
  const agent = props.mode === "edit" ? props.agent : undefined;
  const editing = props.mode === "edit";
  const agentId = agent?.agent_id;
  const fieldId = (name: string) => `${editing ? "edit-" : ""}agent-${name}`;
  const t = useTranslations("agents");
  const td = useTranslations("agentDetail");
  const tc = useTranslations("common");
  const [open, setOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [agentIdTouched, setAgentIdTouched] = useState(false);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [conflicted, setConflicted] = useState(false);
  const [snapshot, setSnapshot] = useState(agent);
  const [form, setForm] = useState(() => agent ? formFromAgent(agent) : createForm());

  function handleOpenChange(nextOpen: boolean) {
    if (nextOpen && agent) {
      setSnapshot(agent);
      setForm(formFromAgent(agent));
      setAdvancedOpen(false);
      setConflicted(false);
    }
    setOpen(nextOpen);
  }

  const managerOptions = useMemo(
    () =>
      availableAgents
        .filter((item) => item.id !== agentId)
        .sort((a, b) => a.name.localeCompare(b.name)),
    [agentId, availableAgents],
  );
  const selectedRoleValue = editing ? roleSelectValue(form.role) : form.role;
  const canSubmit = Boolean(form.displayName.trim() && (editing ? form.role.trim() : form.agentId.trim()));

  function selectRoleTemplate(roleTemplate: string) {
    const template = ORGANIZATION_ROLE_TEMPLATES.find(
      (item) => item.agentId === roleTemplate,
    );
    if (!template) {
      setForm((current) => ({
        ...current,
        roleTemplate: CUSTOM_TEMPLATE_VALUE,
      }));
      return;
    }
    setForm((current) => ({
      ...current,
      roleTemplate,
      agentId: template.agentId,
      displayName: template.displayName,
      agentKind: template.agentKind,
      interactionMode: template.interactionMode,
      role: template.role,
      title: template.title,
      domain: template.domain,
      reportsTo: "none",
      adapterType: current.adapterType || "http",
      contextSources: "control_plane",
      subscribedEvents: "",
      publishedEvents: "",
    }));
    setAgentIdTouched(true);
  }

  function changeAdapterType(adapterType: string) {
    setForm((current) => ({
      ...current,
      ...(snapshot ? readAgentAdapterFields(
        adapterType === snapshot.adapter_type ? snapshot.adapter_config : {},
      ) : {}),
      adapterType,
      maxCostUsd: current.maxCostUsd,
      heartbeatEnabled: current.heartbeatEnabled,
      heartbeatIntervalSeconds: current.heartbeatIntervalSeconds,
    }));
  }

  async function reloadDefinition() {
    if (!snapshot) return;
    setSubmitting(true);
    try {
      const current = await getControlPlaneAgent(snapshot.agent_id, snapshot.company_id);
      setSnapshot(current);
      setForm(formFromAgent(current));
      setConflicted(false);
    } catch {
      toast.error(tc("error"));
    } finally {
      setSubmitting(false);
    }
  }

  async function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (editing && (conflicted || submitting)) return;
    if (form.heartbeatEnabled && !isValidHeartbeatInterval(form.heartbeatIntervalSeconds)) {
      setAdvancedOpen(true);
      return;
    }
    setSubmitting(true);
    try {
      const fields = {
        display_name: form.displayName,
        agent_kind: form.agentKind,
        interaction_mode: form.interactionMode,
        role: form.role,
        title: form.title,
        domain: form.domain,
        reports_to_agent_id: form.reportsTo === "none" ? null : form.reportsTo,
        adapter_type: form.adapterType,
        adapter_config: buildAgentAdapterConfig(
          form,
          snapshot && form.adapterType === snapshot.adapter_type ? snapshot.adapter_config : undefined,
        ),
        permissions: parseLines(form.permissions),
        context_sources: parseLines(form.contextSources),
        capabilities: parseLines(form.capabilities),
        responsibilities: parseLines(form.responsibilities),
        subscribed_events: parseLines(form.subscribedEvents),
        published_events: parseLines(form.publishedEvents),
        created_by: "frontend",
      };

      if (props.mode === "edit" && snapshot) {
        const approvalPolicy = { ...snapshot.escalation_policy };
        if (form.approvalRequired !== (approvalPolicy.approval_required === true)) {
          approvalPolicy.approval_required = form.approvalRequired;
        }
        const updated = await updateControlPlaneAgent(snapshot.agent_id, {
          ...fields,
          company_id: snapshot.company_id,
          agent_id: snapshot.agent_id,
          escalation_policy: approvalPolicy,
          budget_policy_id: snapshot.budget_policy_id,
          metadata: snapshot.metadata,
          expected_updated_at: snapshot.updated_at,
        });
        toast.success(td("agentUpdateSuccess"));
        setOpen(false);
        props.onUpdated?.(updated);
      } else if (props.mode === "create") {
        await createControlPlaneAgent({
          ...fields,
          agent_id: form.agentId,
          escalation_policy: form.approvalRequired ? { approval_required: true } : undefined,
        });
        toast.success(t("createSuccess"));
        setOpen(false);
        setForm(createForm());
        setAgentIdTouched(false);
        setAdvancedOpen(false);
        props.onCreated?.();
      }
    } catch (error) {
      if (editing && error instanceof ApiClientError && error.status === 409 && error.detail === "agent_role_changed") {
        setConflicted(true);
      } else {
        toast.error(tc("error"));
      }
    } finally {
      setSubmitting(false);
    }
  }

  const titleField = (
    <div className="space-y-2">
      <Label htmlFor={fieldId("title")}>{t("titleField")}</Label>
      <Input
        id={fieldId("title")}
        value={form.title}
        onChange={(event) =>
          setForm((current) => ({
            ...current,
            title: event.target.value,
          }))
        }
      />
    </div>
  );

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogTrigger asChild>
        {editing ? (
          <Button type="button" variant="outline">
            <Pencil />
            {td("editAgent")}
          </Button>
        ) : (
          <Button>
            <UserPlus />
            {t("createAgent")}
          </Button>
        )}
      </DialogTrigger>
      <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-3xl">
        <DialogHeader>
          <DialogTitle>{editing ? td("editAgent") : t("createAgent")}</DialogTitle>
          <DialogDescription>{editing ? td("editAgentDescription") : t("createAgentDescription")}</DialogDescription>
        </DialogHeader>

        <form className="space-y-5" onSubmit={onSubmit}>
          {conflicted && (
            <div className="space-y-2 rounded-lg border p-3">
              <p role="alert" className="text-sm">{td("agentUpdateConflict")}</p>
              <Button type="button" variant="outline" disabled={submitting} onClick={reloadDefinition}>
                {td("reloadAgent")}
              </Button>
            </div>
          )}
          <FormSection title={t("operatorBasics")} description={t("operatorBasicsDescription")}>
            {!editing && (
              <div className="space-y-2 md:col-span-2">
                <Label htmlFor={fieldId("role-template")}>{t("roleTemplate")}</Label>
                <Select
                  value={form.roleTemplate}
                  onValueChange={selectRoleTemplate}
                >
                  <SelectTrigger id={fieldId("role-template")} className="w-full">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={CUSTOM_TEMPLATE_VALUE}>{t("customRole")}</SelectItem>
                    {ORGANIZATION_ROLE_TEMPLATES.map((template) => (
                      <SelectItem key={template.agentId} value={template.agentId}>
                        {template.displayName}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <FieldNote>{t("roleTemplateHelp")}</FieldNote>
              </div>
            )}
            <div className="space-y-2">
              <Label htmlFor={fieldId("name")}>{t("agentName")}</Label>
              <Input
                id={fieldId("name")}
                value={form.displayName}
                onChange={(event) => {
                  const displayName = event.target.value;
                  setForm((current) => ({
                    ...current,
                    displayName,
                    ...(editing ? {} : {
                      roleTemplate: CUSTOM_TEMPLATE_VALUE,
                      agentId: agentIdTouched ? current.agentId : slugify(displayName),
                    }),
                  }));
                }}
                required
              />
            </div>
            {!editing && titleField}
            <div className="space-y-2">
              <Label htmlFor={fieldId("role-select")}>{t("role")}</Label>
              <Select
                value={selectedRoleValue}
                onValueChange={(role) => {
                  if (role === CUSTOM_ROLE_VALUE) {
                    setForm((current) => ({ ...current, role: "" }));
                    return;
                  }
                  const roleOption = getAgentRoleOption(role);
                  setForm((current) => ({
                    ...current,
                    role,
                    title:
                      roleOption && shouldUseSuggestedTitle(current.title, current.role)
                        ? roleOption.title
                        : current.title,
                    domain: roleOption?.domain ?? current.domain,
                  }));
                }}
              >
                <SelectTrigger id={fieldId("role-select")} className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {AGENT_ROLE_OPTIONS.map((role) => (
                    <SelectItem key={role.id} value={role.id}>
                      {t(`agentRoles.${role.id}`)}
                    </SelectItem>
                  ))}
                  {editing && <SelectItem value={CUSTOM_ROLE_VALUE}>{t("customRole")}</SelectItem>}
                </SelectContent>
              </Select>
              {editing && selectedRoleValue === CUSTOM_ROLE_VALUE && (
                <div className="space-y-2">
                  <Label htmlFor={fieldId("role")}>{t("customRoleValue")}</Label>
                  <Input
                    id={fieldId("role")}
                    value={form.role}
                    onChange={(event) =>
                      setForm((current) => ({ ...current, role: event.target.value }))
                    }
                    placeholder={t("customRoleValuePlaceholder")}
                    required
                  />
                </div>
              )}
            </div>
            {editing && titleField}
            <div className="space-y-2">
              <Label htmlFor={fieldId("domain")}>{t("domain")}</Label>
              <Select
                value={form.domain}
                onValueChange={(domain) =>
                  setForm((current) => ({
                    ...current,
                    domain: domain as AgentDomain,
                  }))
                }
              >
                <SelectTrigger id={fieldId("domain")} className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {DOMAIN_LIST.map((domain) => (
                    <SelectItem key={domain.id} value={domain.id}>
                      {domain.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-2 md:col-span-2">
              <Label htmlFor={fieldId("reports-to")}>{t("reportsTo")}</Label>
              <Select
                value={form.reportsTo}
                onValueChange={(reportsTo) => setForm((current) => ({ ...current, reportsTo }))}
              >
                <SelectTrigger id={fieldId("reports-to")} className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="none">{t("noManager")}</SelectItem>
                  {managerOptions.map((manager) => (
                    <SelectItem key={manager.id} value={manager.id}>
                      {manager.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-2">
              <Label htmlFor={fieldId("capabilities")}>{t("capabilities")}</Label>
              <Textarea
                id={fieldId("capabilities")}
                value={form.capabilities}
                onChange={(event) =>
                  setForm((current) => ({
                    ...current,
                    capabilities: event.target.value,
                  }))
                }
                rows={editing ? undefined : 4}
                className={editing ? "min-h-24" : undefined}
                placeholder={t("capabilitiesPlaceholder")}
              />
              <FieldNote>{t("onePerLine")}</FieldNote>
            </div>
            <div className="space-y-2">
              <Label htmlFor={fieldId("responsibilities")}>{t("responsibilities")}</Label>
              <Textarea
                id={fieldId("responsibilities")}
                value={form.responsibilities}
                onChange={(event) =>
                  setForm((current) => ({
                    ...current,
                    responsibilities: event.target.value,
                  }))
                }
                rows={editing ? undefined : 4}
                className={editing ? "min-h-24" : undefined}
                placeholder={t("responsibilitiesPlaceholder")}
              />
              <FieldNote>{t("onePerLine")}</FieldNote>
            </div>
          </FormSection>

          <Collapsible open={advancedOpen} onOpenChange={setAdvancedOpen}>
            <section className="rounded-lg border border-zinc-200/80 p-4 dark:border-white/10">
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                <div className="space-y-1">
                  <h3 className="text-sm font-semibold">{t("advancedSettings")}</h3>
                  <p className="text-muted-foreground text-xs leading-5">
                    {t("advancedSettingsDescription")}
                  </p>
                </div>
                <CollapsibleTrigger asChild>
                  <Button type="button" variant="outline" size="sm">
                    <Settings2 className="size-4" />
                    {advancedOpen ? t("hideAdvanced") : t("showAdvanced")}
                  </Button>
                </CollapsibleTrigger>
              </div>
              <CollapsibleContent>
                <div className="mt-4 grid gap-4 md:grid-cols-2">
                  <div className="space-y-2">
                    <Label htmlFor={fieldId("id")}>{t("agentId")}</Label>
                    {editing ? (
                      <Input id={fieldId("id")} value={agentId} disabled />
                    ) : (
                      <Input
                        id={fieldId("id")}
                        value={form.agentId}
                        pattern="^[a-z0-9][a-z0-9._-]*$"
                        onChange={(event) => {
                          setAgentIdTouched(true);
                          setForm((current) => ({
                            ...current,
                            roleTemplate: CUSTOM_TEMPLATE_VALUE,
                            agentId: slugify(event.target.value),
                          }));
                        }}
                      />
                    )}
                    <FieldNote>{t("agentIdHelp")}</FieldNote>
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor={fieldId("kind")}>{t("agentKind")}</Label>
                    <Select
                      value={form.agentKind}
                      onValueChange={(agentKind) => {
                        const nextKind = agentKind as AgentKind;
                        setForm((current) => ({
                          ...current,
                          agentKind: nextKind,
                          interactionMode: editing ? current.interactionMode : defaultInteractionMode(nextKind),
                        }));
                      }}
                    >
                      <SelectTrigger id={fieldId("kind")} className="w-full">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {AGENT_KIND_OPTIONS.map((agentKind) => (
                          <SelectItem key={agentKind} value={agentKind}>
                            {t(`agentKinds.${agentKind}`)}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor={fieldId("interaction-mode")}>{t("interactionMode")}</Label>
                    <Select
                      value={form.interactionMode}
                      onValueChange={(interactionMode) =>
                        setForm((current) => ({
                          ...current,
                          interactionMode: interactionMode as AgentInteractionMode,
                        }))
                      }
                    >
                      <SelectTrigger id={fieldId("interaction-mode")} className="w-full">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {INTERACTION_MODE_OPTIONS.map((interactionMode) => (
                          <SelectItem key={interactionMode} value={interactionMode}>
                            {t(`interactionModes.${interactionMode}`)}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                    <FieldNote>
                      {t(`interactionModeDescriptions.${form.interactionMode}`)}
                    </FieldNote>
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor={fieldId("adapter-type")}>{t("adapterType")}</Label>
                    <Select
                      value={form.adapterType}
                      onValueChange={changeAdapterType}
                    >
                      <SelectTrigger id={fieldId("adapter-type")} className="w-full">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {ADAPTER_TYPES.map((adapterType) => (
                          <SelectItem key={adapterType} value={adapterType}>
                            {t(`adapterTypeOptions.${adapterType}`)}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                  <AgentExecutionPolicyFields
                    adapterType={form.adapterType}
                    permissions={form.permissions}
                    maxCostUsd={form.maxCostUsd}
                    heartbeatEnabled={form.heartbeatEnabled}
                    heartbeatIntervalSeconds={form.heartbeatIntervalSeconds}
                    approvalRequired={form.approvalRequired}
                    onPermissionsChange={(permissions) => setForm((current) => ({ ...current, permissions }))}
                    onMaxCostChange={(maxCostUsd) => setForm((current) => ({ ...current, maxCostUsd }))}
                    onHeartbeatEnabledChange={(heartbeatEnabled) => setForm((current) => ({ ...current, heartbeatEnabled }))}
                    onHeartbeatIntervalChange={(heartbeatIntervalSeconds) => setForm((current) => ({ ...current, heartbeatIntervalSeconds }))}
                    onApprovalRequiredChange={(approvalRequired) => setForm((current) => ({ ...current, approvalRequired }))}
                  />
                  <div className="space-y-2">
                    <Label htmlFor={fieldId("model")}>{t("model")}</Label>
                    <Input
                      id={fieldId("model")}
                      value={form.model}
                      onChange={(event) =>
                        setForm((current) => ({
                          ...current,
                          model: event.target.value,
                        }))
                      }
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor={fieldId("base-url")}>{t("baseUrl")}</Label>
                    <Input
                      id={fieldId("base-url")}
                      value={form.baseUrl}
                      onChange={(event) =>
                        setForm((current) => ({
                          ...current,
                          baseUrl: event.target.value,
                        }))
                      }
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor={fieldId("path")}>{t("requestPath")}</Label>
                    <Input
                      id={fieldId("path")}
                      value={form.path}
                      onChange={(event) =>
                        setForm((current) => ({
                          ...current,
                          path: event.target.value,
                        }))
                      }
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor={fieldId("cwd")}>{t("workingDirectory")}</Label>
                    <Input
                      id={fieldId("cwd")}
                      value={form.cwd}
                      onChange={(event) =>
                        setForm((current) => ({
                          ...current,
                          cwd: event.target.value,
                        }))
                      }
                    />
                  </div>
                  <div className="space-y-2 md:col-span-2">
                    <Label htmlFor={fieldId("command")}>{t("command")}</Label>
                    <Input
                      id={fieldId("command")}
                      value={form.command}
                      onChange={(event) =>
                        setForm((current) => ({
                          ...current,
                          command: event.target.value,
                        }))
                      }
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor={editing ? fieldId("context") : fieldId("context-sources")}>{t("contextSources")}</Label>
                    <Textarea
                      id={editing ? fieldId("context") : fieldId("context-sources")}
                      placeholder={editing ? undefined : CONTEXT_SOURCE_OPTIONS.join("\n")}
                      value={form.contextSources}
                      onChange={(event) =>
                        setForm((current) => ({
                          ...current,
                          contextSources: event.target.value,
                        }))
                      }
                      rows={editing ? undefined : 4}
                      className={editing ? "min-h-24 font-mono text-sm" : undefined}
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor={editing ? fieldId("subscribed") : fieldId("subscribed-events")}>{t("subscribedEvents")}</Label>
                    <Textarea
                      id={editing ? fieldId("subscribed") : fieldId("subscribed-events")}
                      value={form.subscribedEvents}
                      onChange={(event) =>
                        setForm((current) => ({
                          ...current,
                          subscribedEvents: event.target.value,
                        }))
                      }
                      rows={editing ? undefined : 4}
                      className={editing ? "min-h-24 font-mono text-sm" : undefined}
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor={editing ? fieldId("published") : fieldId("published-events")}>{t("publishedEvents")}</Label>
                    <Textarea
                      id={editing ? fieldId("published") : fieldId("published-events")}
                      value={form.publishedEvents}
                      onChange={(event) =>
                        setForm((current) => ({
                          ...current,
                          publishedEvents: event.target.value,
                        }))
                      }
                      rows={editing ? undefined : 4}
                      className={editing ? "min-h-24 font-mono text-sm" : undefined}
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor={fieldId("prompt-template")}>{t("promptTemplate")}</Label>
                    <Textarea
                      id={fieldId("prompt-template")}
                      value={form.promptTemplate}
                      onChange={(event) =>
                        setForm((current) => ({
                          ...current,
                          promptTemplate: event.target.value,
                        }))
                      }
                      rows={editing ? undefined : 4}
                      className={editing ? "min-h-24 font-mono text-sm" : undefined}
                    />
                  </div>
                </div>
              </CollapsibleContent>
            </section>
          </Collapsible>

          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => setOpen(false)}>
              {tc("cancel")}
            </Button>
            <Button type="submit" disabled={submitting || conflicted || !canSubmit}>
              {submitting && <Loader2 className="animate-spin" />}
              {editing && !submitting && <Save />}
              {editing ? td(submitting ? "agentUpdating" : "saveAgent") : tc("save")}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
