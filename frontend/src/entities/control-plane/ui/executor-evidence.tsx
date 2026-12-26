"use client";

import { useId, useState } from "react";
import { useFormatter, useTranslations } from "next-intl";

import { Button } from "@/shared/ui/button";
import type { ExecutorEvidence } from "../model/artifact-outcome";

export function ExecutorEvidenceCard({ evidence }: { evidence: ExecutorEvidence }) {
  const t = useTranslations("controlPlane.executorEvidence");
  const format = useFormatter();
  const summaryId = useId();
  const { total, discrepancies, reportReferences, summary, hasAdditionalEvidence } = evidence;
  const [visibleSummary, setVisibleSummary] = useState<string>();
  const showSummary = visibleSummary === summary;
  const title = t("title");
  const counts = [[t("total"), total], [t("discrepancies"), discrepancies]] as const;

  return (
    <section aria-label={title} className="mt-3 space-y-2 rounded-md border p-3 text-sm">
      <h3 className="font-semibold">{title}</h3>
      {(total !== undefined || discrepancies !== undefined) && (
        <dl className="space-y-1">
          {counts.map(([label, count]) => count !== undefined && (
            <div key={label} className="flex flex-wrap justify-between gap-x-3">
              <dt className="text-muted-foreground">{label}</dt>
              <dd className="tabular-nums">{format.number(count)}</dd>
            </div>
          ))}
        </dl>
      )}
      {reportReferences.length > 0 && (
        <div>
          <p className="text-muted-foreground">{t("reportReferences")}</p>
          <ul className="list-disc ps-5">
            {reportReferences.map((reference) => (
              <li key={reference}>
                <code className="wrap-anywhere">{reference}</code>
              </li>
            ))}
          </ul>
        </div>
      )}
      {summary && (
        <div className="space-y-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            aria-expanded={showSummary}
            aria-controls={summaryId}
            onClick={() => setVisibleSummary(showSummary ? undefined : summary)}
          >
            {t(showSummary ? "hideSummary" : "showSummary")}
          </Button>
          <p id={summaryId} hidden={!showSummary} className="wrap-anywhere whitespace-pre-wrap">
            {showSummary ? summary : null}
          </p>
        </div>
      )}
      {hasAdditionalEvidence && <p className="text-muted-foreground">{t("additionalEvidence")}</p>}
    </section>
  );
}
