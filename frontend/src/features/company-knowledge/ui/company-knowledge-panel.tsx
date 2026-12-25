"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";

import { ApiClientError } from "@/lib/api/client";
import { Button } from "@/shared/ui/button";
import { Input } from "@/shared/ui/input";

import {
  createCompanyKnowledge,
  deleteCompanyKnowledge,
  readCompanyKnowledge,
  reviseCompanyKnowledge,
  type CompanyKnowledgeRecord,
} from "../api/company-knowledge";

function parseRoleIds(value: string): string[] {
  return [...new Set(value.split(",").map((role) => role.trim()).filter(Boolean))];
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
  const [artifactId, setArtifactId] = useState("");
  const [roleIds, setRoleIds] = useState("");
  const [retention, setRetention] = useState("");
  const [lookupId, setLookupId] = useState("");
  const [record, setRecord] = useState<CompanyKnowledgeRecord>();
  const [sourceUri, setSourceUri] = useState<string>();
  const [deleteReviewed, setDeleteReviewed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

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
      reader_role_ids: parseRoleIds(roleIds),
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
      <div className="grid gap-3 md:grid-cols-2">
        <Input aria-label={t("sourceArtifact")} value={artifactId} disabled={busy} onChange={(event) => {
          const value = event.target.value;
          if (record && value.trim() !== record.source_artifact_id) showRecord();
          setArtifactId(value);
        }} placeholder={t("sourceArtifactPlaceholder")} />
        <Input aria-label={t("readerRoles")} value={roleIds} disabled={busy} onChange={(event) => setRoleIds(event.target.value)} placeholder={t("readerRolesPlaceholder")} />
        <div className="space-y-1">
          <label className="text-sm" htmlFor="knowledge-retention">{t("retention")}</label>
          <Input id="knowledge-retention" type="datetime-local" value={retention} disabled={busy} onChange={(event) => setRetention(event.target.value)} />
        </div>
        <div className="flex items-end gap-2">
          <Button disabled={busy || !companyId.trim() || !artifactId.trim()} onClick={() => void act(async () => {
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
          <Button variant="outline" disabled={busy || !artifactId.trim()} onClick={() => void act(async () => {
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
