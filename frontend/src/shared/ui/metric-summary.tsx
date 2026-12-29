import type { LucideIcon } from "lucide-react";

import { cn } from "@/lib/utils";

const toneClasses = {
  slate: "bg-slate-100 text-slate-700 dark:bg-slate-900/50 dark:text-slate-200",
  sky: "bg-sky-100 text-sky-700 dark:bg-sky-900/50 dark:text-sky-200",
  amber: "bg-amber-100 text-amber-700 dark:bg-amber-900/50 dark:text-amber-200",
  emerald:
    "bg-emerald-100 text-emerald-700 dark:bg-emerald-900/50 dark:text-emerald-200",
  rose: "bg-rose-100 text-rose-700 dark:bg-rose-900/50 dark:text-rose-200",
};

export interface MetricSummaryItem<Key extends string> {
  key: Key;
  value: number | string;
  icon: LucideIcon;
  tone: keyof typeof toneClasses;
}

interface MetricSummaryProps<Key extends string> {
  ariaLabel: string;
  columns: 3 | 4;
  metrics: readonly MetricSummaryItem<Key>[];
  getText: (key: Key, field: "label" | "description") => string;
}

export function MetricSummary<Key extends string>({
  ariaLabel,
  columns,
  metrics,
  getText,
}: MetricSummaryProps<Key>) {
  return (
    <section
      aria-label={ariaLabel}
      className={cn(
        "grid grid-cols-1 gap-3",
        columns === 3 ? "md:grid-cols-3" : "sm:grid-cols-2 xl:grid-cols-4",
      )}
    >
      {metrics.map(({ key, value, icon: Icon, tone }) => (
        <div key={key} className="rounded-lg border bg-card p-4">
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0">
              <div className="text-3xl font-semibold leading-none tracking-normal tabular-nums">
                {value}
              </div>
              <p className="mt-2 text-sm font-medium">{getText(key, "label")}</p>
              <p className="mt-1 text-xs text-muted-foreground">
                {getText(key, "description")}
              </p>
            </div>
            <div
              className={cn(
                "flex size-10 shrink-0 items-center justify-center rounded-lg",
                toneClasses[tone],
              )}
            >
              <Icon className="size-5" />
            </div>
          </div>
        </div>
      ))}
    </section>
  );
}
