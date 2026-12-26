import { useTranslations } from "next-intl";

import type { SyntheticOperatingReport } from "../model/artifact-outcome";

const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const integer = new Intl.NumberFormat("en-US");

export function SyntheticOperatingReportCard({ report }: { report: SyntheticOperatingReport }) {
  const t = useTranslations("controlPlane");
  const title = t("syntheticOperatingReport.title");
  const rows = [
    [t("period"), report.period],
    [t("syntheticOperatingReport.recognizedRevenue"), usd.format(report.recognized_revenue_usd)],
    [t("syntheticOperatingReport.operatingExpenses"), usd.format(report.operating_expense_usd)],
    [t("syntheticOperatingReport.netOperatingIncome"), usd.format(report.net_operating_income_usd)],
    [t("syntheticOperatingReport.openWorkItems"), integer.format(report.open_work_items)],
    [t("syntheticOperatingReport.atRiskWorkItems"), integer.format(report.at_risk_work_items)],
  ];

  return (
    <section aria-label={title} className="mt-3 rounded-md border p-3">
      <h3 className="text-sm font-semibold">{title}</h3>
      <dl className="mt-2 space-y-1 text-sm">
        {rows.map(([label, value]) => (
          <div key={label} className="flex flex-wrap justify-between gap-x-3">
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="wrap-anywhere tabular-nums">{value}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}
