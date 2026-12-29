"use client";

import { useMemo, useState } from "react";
import { CheckCircle2, MessageSquareText, Search } from "lucide-react";
import { useTranslations } from "next-intl";
import { toast } from "sonner";

import { MessageSearch } from "./message-search";
import { MessageTable } from "./message-table";
import { MetricSummary, type MetricSummaryItem } from "@/shared/ui/metric-summary";
import { PageHeader } from "@/shared/ui/page-header";
import { searchMessages } from "@/lib/api/messages";
import type { MessageSearchParams, MessageSearchResult } from "@/lib/api/types";

type MessageSummaryKey = "shown" | "extracted" | "sessions";

function summarizeMessages(
  results: MessageSearchResult[],
): MetricSummaryItem<MessageSummaryKey>[] {
  const sessionCount = new Set(
    results.map((result) => result.session_id).filter(Boolean),
  ).size;

  return [
    { key: "shown", value: results.length, icon: Search, tone: "slate" },
    {
      key: "extracted",
      value: results.filter((result) => result.extracted).length,
      icon: CheckCircle2,
      tone: "emerald",
    },
    {
      key: "sessions",
      value: sessionCount,
      icon: MessageSquareText,
      tone: "sky",
    },
  ];
}

function MessageSearchSummary({ results }: { results: MessageSearchResult[] }) {
  const t = useTranslations("messages");
  const metrics = useMemo(() => summarizeMessages(results), [results]);

  return (
    <MetricSummary
      ariaLabel={t("summaryAriaLabel")}
      columns={3}
      metrics={metrics}
      getText={(key, field) => t(`summary.${key}.${field}`)}
    />
  );
}

export function MessagesPageWidget() {
  const t = useTranslations("messages");
  const tc = useTranslations("common");
  const [params, setParams] = useState<MessageSearchParams>({});
  const [results, setResults] = useState<MessageSearchResult[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [hasSearched, setHasSearched] = useState(false);

  async function handleSearch() {
    setIsLoading(true);
    setHasSearched(true);
    try {
      const data = await searchMessages(params);
      setResults(data);
    } catch (err) {
      console.error("[messages] Search failed:", err);
      toast.error(tc("error"));
    } finally {
      setIsLoading(false);
    }
  }

  return (
    <div className="space-y-6">
      <PageHeader title={t("title")} description={t("description")} />
      <MessageSearch
        params={params}
        onChange={setParams}
        onSearch={handleSearch}
        isLoading={isLoading}
      />
      {hasSearched && !isLoading ? <MessageSearchSummary results={results} /> : null}
      {hasSearched && <MessageTable data={results} isLoading={isLoading} />}
    </div>
  );
}
