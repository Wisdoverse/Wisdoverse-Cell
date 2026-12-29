"use client";

import { useMemo } from "react";
import { CircleHelp, FileText, Timer } from "lucide-react";
import { useTranslations } from "next-intl";

import { QuestionCard } from "@/features/question-answer";
import { MetricSummary, type MetricSummaryItem } from "@/shared/ui/metric-summary";
import { PageHeader } from "@/shared/ui/page-header";
import { QueryBoundary } from "@/shared/ui/query-boundary";
import { useQuestions } from "@/entities/question";
import type { OpenQuestion } from "@/lib/api/types";

type QuestionSummaryKey = "waiting" | "withContext" | "oldest";

function daysSince(dateStr: string | undefined): number | null {
  if (!dateStr) return null;
  const timestamp = new Date(dateStr).getTime();
  if (Number.isNaN(timestamp)) return null;
  return Math.max(0, Math.floor((Date.now() - timestamp) / 86400000));
}

function summarizeQuestions(
  questions: OpenQuestion[],
): MetricSummaryItem<QuestionSummaryKey>[] {
  const withContext = questions.filter((question) => question.context).length;
  const oldestQuestion = questions
    .filter((question) => question.created_at)
    .sort(
      (a, b) =>
        new Date(a.created_at).getTime() - new Date(b.created_at).getTime(),
    )[0];
  const oldestDays = daysSince(oldestQuestion?.created_at);

  return [
    { key: "waiting", value: questions.length, icon: CircleHelp, tone: "amber" },
    { key: "withContext", value: withContext, icon: FileText, tone: "sky" },
    {
      key: "oldest",
      value: oldestDays == null ? "-" : oldestDays,
      icon: Timer,
      tone: "slate",
    },
  ];
}

function QuestionSummary({ questions }: { questions: OpenQuestion[] }) {
  const t = useTranslations("questions");
  const metrics = useMemo(() => summarizeQuestions(questions), [questions]);

  return (
    <MetricSummary
      ariaLabel={t("summaryAriaLabel")}
      columns={3}
      metrics={metrics}
      getText={(key, field) => t(`summary.${key}.${field}`)}
    />
  );
}

export function QuestionsPageWidget() {
  const t = useTranslations("questions");
  const { data, error, isLoading, mutate } = useQuestions();

  return (
    <div className="space-y-6">
      <PageHeader title={t("title")} description={t("description")} />
      <QueryBoundary
        data={data}
        error={error}
        isLoading={isLoading}
        isEmpty={(questions) => questions.length === 0}
        emptyMessage={t("noQuestions")}
        onRetry={() => mutate()}
      >
        {(questions) => (
          <div className="space-y-6">
            <QuestionSummary questions={questions} />
            <div className="space-y-4">
              {questions.map((question) => (
                <QuestionCard
                  key={question.id}
                  question={question}
                  onAnswered={() => mutate()}
                />
              ))}
            </div>
          </div>
        )}
      </QueryBoundary>
    </div>
  );
}
