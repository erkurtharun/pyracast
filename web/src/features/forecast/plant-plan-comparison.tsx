import { useTranslations } from "next-intl";
import { useId } from "react";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";

export function PlantPlanComparison({
    days,
    summary,
    timezone,
    daySlot,
}: {
    days: readonly components["schemas"]["PerformanceDay"][];
    summary: components["schemas"]["PlanComparisonOutput"];
    timezone: string;
    daySlot: string | null | undefined;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const id = useId();
    if (summary.availability === "missing_plan")
        return <p className="fine">{t("official_plan_missing")}</p>;
    if (
        summary.availability !== "available" ||
        !summary.planned_hours ||
        !days.some((day) => day.plan_comparison?.measurement_basis_matches)
    )
        return null;

    const planSlot =
        days.length === 1 ? days[0]?.plan_comparison?.forecast_slot_at : null;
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
                    {planSlot &&
                        (!daySlot ||
                            Date.parse(planSlot) !== Date.parse(daySlot)) && (
                            <p className="fine">
                                <time dateTime={planSlot}>
                                    {t("plan_forecast_time", {
                                        reference: format.time(
                                            planSlot,
                                            timezone,
                                        ),
                                    })}
                                </time>
                            </p>
                        )}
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
        </article>
    );
}
