import Decimal from "decimal.js-light";

export function formatCost(value: number | string, locale?: string): string {
  const minimum = 0.000001;
  const cost = new Decimal(value);
  if (cost.gt(Number.MAX_VALUE)) return `$${cost.toDecimalPlaces(6)}`;
  const belowMinimum = cost.gt(0) && cost.lt(minimum);
  const amount = new Intl.NumberFormat(locale, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 6,
    roundingMode: "halfExpand",
  }).format(belowMinimum ? minimum : cost.toString() as Intl.StringNumericLiteral);
  return `${belowMinimum ? "<" : ""}$${amount}`;
}
