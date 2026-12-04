import { useTranslations } from "next-intl";
import { useId } from "react";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";

export function PlantPlanComparison({
    summary,
}: {
    summary: components["schemas"]["PlanComparisonOutput"];
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const id = useId();
    if (summary.availability !== "available")
        return (
            <p className="fine">
                {t(
                    summary.availability === "missing_mapping"
                        ? "official_plan_missing_mapping"
                        : "official_plan_missing",
                )}
            </p>
        );
    if (!summary.planned_hours) return null;

    const delta = summary.absolute_error_reduction_mwh;
    const size = Math.abs(delta ?? 0);
    const amount =
        size > 0 && size < 0.01
            ? `<${format.rounded(0.01, "MWh")}`
            : format.rounded(size, "MWh");
    return (
        <article className="plan-comparison" aria-labelledby={id}>
            <h3 id={id}>{t("plan_comparison")}</h3>
            {delta != null && (
                <>
                    <p className="plan-verdict">
                        {t("plan_verdict", {
                            direction:
                                delta > 0
                                    ? "lower"
                                    : delta < 0
                                      ? "higher"
                                      : "equal",
                            amount,
                        })}
                    </p>
                    <dl className="plan-errors">
                        <div>
                            <dt>{t("official_plan_deviation")}</dt>
                            <dd>
                                {format.rounded(
                                    summary.plan_absolute_error_mwh,
                                    "MWh",
                                )}
                                &nbsp;MWh
                            </dd>
                        </div>
                        <div>
                            <dt>{t("pyracast_deviation")}</dt>
                            <dd>
                                {format.rounded(
                                    summary.forecast_absolute_error_mwh,
                                    "MWh",
                                )}
                                &nbsp;MWh
                            </dd>
                        </div>
                    </dl>
                </>
            )}
            <p className="fine">
                {t("plan_coverage", {
                    matched: summary.matched_hours,
                    planned: summary.planned_hours,
                })}
            </p>
            {summary.incompatible_plan_days > 0 && (
                <p className="fine">
                    {t("official_plan_meter_mismatch", {
                        count: summary.incompatible_plan_days,
                    })}
                </p>
            )}
            <details className="plan-cutoff">
                <summary>{t("plan_cutoff_label")}</summary>
                <p className="fine">{t("official_plan_cutoff_help")}</p>
                {summary.historical_assumed_days > 0 && (
                    <p className="fine">
                        {t("plan_assumed_configurations", {
                            count: summary.historical_assumed_days,
                        })}
                    </p>
                )}
            </details>
        </article>
    );
}
