"use client";

import { useId, useRef, useState } from "react";
import { useTranslations } from "next-intl";

import { listControlPlaneAgents, type ControlPlaneAgentDefinition } from "@/entities/agent";
import { ApiClientError } from "@/lib/api/client";
import { Button } from "@/shared/ui/button";
import { Input } from "@/shared/ui/input";
import { Textarea } from "@/shared/ui/textarea";

import {
  createCompanyKnowledge,
  deleteCompanyKnowledge,
  readCompanyKnowledge,
  reviseCompanyKnowledge,
  type CompanyKnowledgeRecord,
} from "../api/company-knowledge";

const readerRoleLookupPageLimit = 500;
const readerRoleLimit = 100;
type ReaderRoleChoice = Pick<ControlPlaneAgentDefinition, "agent_id" | "display_name" | "role_id">;
type ReaderRoleLookup =
  | { status: "loading" | "failed" }
  | { status: "loaded"; choices: ReaderRoleChoice[]; partial: boolean };

function readerRoleChoices(agents: ControlPlaneAgentDefinition[], companyId: string): ReaderRoleChoice[] {
  const scoped = agents.filter((agent) => agent?.company_id === companyId);
  return scoped.filter(({ agent_id, display_name, role_id }, index) => (
    typeof agent_id === "string" && Boolean(agent_id.trim()) &&
    typeof display_name === "string" && Boolean(display_name.trim()) &&
    typeof role_id === "string" && role_id.length > 0 && !/[,\s\p{Cc}]/u.test(role_id) &&
    !scoped.some((other, otherIndex) => otherIndex !== index && (
      other.agent_id === agent_id || other.role_id === role_id
    ))
  )).map(({ agent_id, display_name, role_id }) => ({ agent_id, display_name, role_id }));
}

function parseRoleIds(value: string): Set<string> {
  return new Set(value.split(",").map((role) => role.trim()).filter(Boolean));
}

function retentionValue(value: string): string | null {
  if (!value) return null;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) throw new Error("invalid_retention_date");
  return date.toISOString();
}

function retentionInputValue(value: string | null): string {
  if (!value) return "";
  const date = new Date(value);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

export function CompanyKnowledgePanel({ companyId }: { companyId: string }) {
  const t = useTranslations("companyKnowledge");
  const readerRolesHintId = useId();
  const readerRolesInputRef = useRef<HTMLTextAreaElement>(null);
  const retentionInputRef = useRef<HTMLInputElement>(null);
  const [artifactId, setArtifactId] = useState("");
  const [roleIds, setRoleIds] = useState("");
  const [readerRoleLookup, setReaderRoleLookup] = useState<ReaderRoleLookup>();
  const [retention, setRetention] = useState("");
  const [lookupId, setLookupId] = useState("");
  const [record, setRecord] = useState<CompanyKnowledgeRecord>();
  const [sourceUri, setSourceUri] = useState<string>();
  const [deleteReviewed, setDeleteReviewed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const editedRoleIds = parseRoleIds(roleIds);
  const readerRoleLimitReached = editedRoleIds.size >= readerRoleLimit;
  const readerRoleLimitExceeded = editedRoleIds.size > readerRoleLimit;

  async function loadReaderRoles() {
    if (!companyId || readerRoleLookup?.status === "loading") return;
    setReaderRoleLookup({ status: "loading" });
    try {
      const { agents, total } = await listControlPlaneAgents({ company_id: companyId, limit: readerRoleLookupPageLimit });
      setReaderRoleLookup({
        status: "loaded",
        choices: readerRoleChoices(agents, companyId),
        partial: agents.length >= readerRoleLookupPageLimit || total > agents.length,
      });
    } catch {
      setReaderRoleLookup({ status: "failed" });
    }
  }

  function toggleReaderRole(roleId: string, checked: boolean) {
    setRoleIds((current) => {
      const next = parseRoleIds(current);
      if (checked) next.add(roleId);
      else next.delete(roleId);
      return [...next].join(", ");
    });
  }

  async function act(action: () => Promise<void>) {
    setBusy(true); setError("");
    try { await action(); }
    catch (cause) {
      if (cause instanceof ApiClientError && (cause.status === 409 || cause.status === 404)) showRecord();
      setError(cause instanceof Error ? cause.message : String(cause));
    }
    finally { setBusy(false); }
  }

  function showRecord(next?: CompanyKnowledgeRecord, uri?: string) {
    setRecord(next);
    setSourceUri(uri);
    setDeleteReviewed(false);
    setArtifactId(next?.source_artifact_id ?? "");
    setRoleIds(next?.reader_role_ids.join(", ") ?? "");
    setRetention(retentionInputValue(next?.retention_until ?? null));
    if (next) setLookupId(next.knowledge_id);
  }

  function payload(originalRetention: string | null = null) {
    return {
      company_id: companyId,
      source_artifact_id: artifactId.trim(),
      reader_role_ids: [...editedRoleIds],
      retention_until: retention === retentionInputValue(originalRetention)
        ? originalRetention
        : retentionValue(retention),
    };
  }

  return (
    <section className="space-y-4 rounded-xl border bg-card p-5">
      <div>
        <h2 className="text-lg font-semibold">{t("title")}</h2>
        <p className="mt-1 text-sm text-muted-foreground">{t("description")}</p>
      </div>
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <Input className="col-span-full" aria-label={t("sourceArtifact")} value={artifactId} disabled={busy} onChange={(event) => {
          const value = event.target.value;
          if (record && value.trim() !== record.source_artifact_id) showRecord();
          setArtifactId(value);
        }} placeholder={t("sourceArtifactPlaceholder")} />
        <div className="col-span-full min-w-0 space-y-2">
          <label className="text-sm font-medium" htmlFor="knowledge-reader-roles">{t("readerRoles")}</label>
          <Textarea
            ref={readerRolesInputRef}
            id="knowledge-reader-roles"
            className="max-h-32 overflow-y-auto"
            aria-describedby={readerRoleLimitReached ? "knowledge-reader-role-limit" : undefined}
            aria-invalid={readerRoleLimitExceeded || undefined}
            value={roleIds}
            disabled={busy}
            onChange={(event) => setRoleIds(event.target.value)}
            placeholder={t("readerRolesPlaceholder")}
          />
          {readerRoleLimitExceeded && (
            <p id="knowledge-reader-role-limit" role="alert" className="text-sm text-destructive">
              {t("readerRoleLimitExceeded", { limit: readerRoleLimit })}
            </p>
          )}
          <Button type="button" variant="outline" disabled={busy || !companyId || readerRoleLookup?.status === "loading"} onClick={() => void loadReaderRoles()}>
            {t("loadReaderRoles")}
          </Button>
          <div role="status" className="text-sm text-muted-foreground">
            {readerRoleLimitReached && !readerRoleLimitExceeded && (
              <p id="knowledge-reader-role-limit">{t("readerRoleLimitReached", { limit: readerRoleLimit })}</p>
            )}
            {readerRoleLookup?.status === "loading" && <p>{t("readerRolesLoading")}</p>}
            {readerRoleLookup?.status === "failed" && <p>{t("readerRolesFailed")}</p>}
            {readerRoleLookup?.status === "loaded" && <>
              {readerRoleLookup.choices.length === 0 && <p>{t("readerRolesEmpty")}</p>}
              {readerRoleLookup.partial && <p>{t("readerRolesPartial")}</p>}
            </>}
          </div>
          {readerRoleLookup?.status === "loaded" && readerRoleLookup.choices.length > 0 && (
            <>
              <p id={readerRolesHintId} className="text-sm text-muted-foreground">{t("readerRolesSkip")}</p>
              <ul aria-describedby={readerRolesHintId} className="max-h-44 divide-y overflow-y-auto rounded-md border">
                {readerRoleLookup.choices.map(({ agent_id, display_name, role_id }) => {
                  const checked = editedRoleIds.has(role_id);
                  return (
                    <li key={role_id}>
                      <label className="flex items-start gap-2 p-2 text-sm">
                        <input
                          type="checkbox"
                          className="mt-1 shrink-0"
                          aria-describedby={readerRolesHintId}
                          checked={checked}
                          disabled={busy || (readerRoleLimitReached && !checked)}
                          onChange={(event) => {
                            const checkbox = event.currentTarget;
                            if (!checkbox.checked && readerRoleLimitExceeded && checkbox.ownerDocument.activeElement === checkbox) {
                              readerRolesInputRef.current?.focus();
                            }
                            toggleReaderRole(role_id, checkbox.checked);
                          }}
                          onKeyDown={(event) => {
                            if (event.key !== "Escape") return;
                            event.preventDefault();
                            retentionInputRef.current?.focus();
                          }}
                        />
                        <span className="min-w-0 wrap-anywhere">
                          <span className="block font-medium">{display_name}</span>
                          <span className="block font-mono text-xs">{agent_id}</span>
                          <span className="block font-mono text-xs">{role_id}</span>
                        </span>
                      </label>
                    </li>
                  );
                })}
              </ul>
            </>
          )}
        </div>
        <div className="space-y-1">
          <label className="text-sm" htmlFor="knowledge-retention">{t("retention")}</label>
          <Input ref={retentionInputRef} id="knowledge-retention" type="datetime-local" value={retention} disabled={busy} onChange={(event) => setRetention(event.target.value)} />
        </div>
        <div className="flex items-end gap-2">
          <Button disabled={busy || readerRoleLimitExceeded || !companyId.trim() || !artifactId.trim()} onClick={() => void act(async () => {
            const created = await createCompanyKnowledge(payload());
            showRecord(created);
          })}>{t("create")}</Button>
        </div>
      </div>
      <div className="flex flex-wrap gap-2 border-t pt-4">
        <Input aria-label={t("knowledgeId")} value={lookupId} disabled={busy} onChange={(event) => {
          const value = event.target.value;
          if (record && value.trim() !== record.knowledge_id) showRecord();
          setLookupId(value);
        }} placeholder={t("knowledgeIdPlaceholder")} />
        <Button variant="outline" disabled={busy || !lookupId.trim() || !companyId.trim()} onClick={() => void act(async () => {
          if (record) showRecord();
          const result = await readCompanyKnowledge(lookupId.trim(), companyId.trim());
          showRecord(result.knowledge, result.source_artifact.uri);
        })}>{t("read")}</Button>
      </div>
      {record && <div className="space-y-3 rounded-lg border p-4" aria-label={t("record")}>
        <dl className="grid gap-2 text-sm md:grid-cols-2">
          <div><dt className="text-muted-foreground">{t("knowledgeId")}</dt><dd className="font-mono">{record.knowledge_id}</dd></div>
          <div><dt className="text-muted-foreground">{t("version")}</dt><dd>{record.version}</dd></div>
          <div><dt className="text-muted-foreground">{t("owner")}</dt><dd>{record.owner_actor_id}</dd></div>
          <div><dt className="text-muted-foreground">{t("readerRoles")}</dt><dd>{record.reader_role_ids.join(", ") || t("noRoleReaders")}</dd></div>
          <div><dt className="text-muted-foreground">{t("sourceArtifact")}</dt><dd>{record.source_artifact_id}</dd></div>
          <div><dt className="text-muted-foreground">{t("retention")}</dt><dd>{record.retention_until ?? t("noRetentionExpiry")}</dd></div>
        </dl>
        {sourceUri && <a className="text-sm underline" href={sourceUri} target="_blank" rel="noreferrer">{t("openSourceArtifact")}</a>}
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" disabled={busy || readerRoleLimitExceeded || !artifactId.trim()} onClick={() => void act(async () => {
            const revised = await reviseCompanyKnowledge(record.knowledge_id, {
              ...payload(record.retention_until),
              expected_version: record.version,
            });
            showRecord(revised, sourceUri);
          })}>{t("reviseAccess")}</Button>
          <label className="flex items-start gap-2 text-xs"><input type="checkbox" checked={deleteReviewed} disabled={busy} onChange={(event) => setDeleteReviewed(event.target.checked)} /><span>{t("deleteReview")}</span></label>
          <Button variant="destructive" disabled={busy || !deleteReviewed} onClick={() => void act(async () => {
            await deleteCompanyKnowledge(record.knowledge_id, companyId, record.version);
            showRecord();
            setLookupId("");
          })}>{t("delete")}</Button>
        </div>
      </div>}
    </section>
  );
}
