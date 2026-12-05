import { useTranslations } from "next-intl";
import { useId, useState } from "react";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { ScrollRegion } from "@/ui/scroll-region";
import { ComparisonDate, ComparisonForecastTime } from "./comparison-date";
import { DailyAccuracyChart } from "./daily-accuracy-chart";

const PAGE_SIZE = 30;

export function DailyComparison({
    data,
    hasPlan,
    caption,
}: {
    data: components["schemas"]["PerformanceOutput"];
    hasPlan: boolean;
    caption: string;
}) {
    const t = useTranslations("ForecastPerformance");
    const interval = useTranslations("ForecastIntervals");
    const source = useTranslations("DataSource");
    const format = useFormat();
    const tableId = useId();
    const [page, setPage] = useState(0);
    const days = data.days.filter(
        (day) =>
            day.status === "matched" ||
            day.measured_energy_mwh != null ||
            day.predicted_energy_mwh != null ||
            (hasPlan && day.plan_comparison?.planned_energy_mwh != null),
    );
    const firstDay = days[0];
    if (!firstDay) return null;
    const firstYear = firstDay.date.slice(0, 4);
    const includeYear = days.some(({ date }) => date.slice(0, 4) !== firstYear);
    const lastPage = Math.ceil(days.length / PAGE_SIZE) - 1;
    const currentPage = Math.min(page, lastPage);
    const offset = currentPage * PAGE_SIZE;
    const end = Math.min(offset + PAGE_SIZE, days.length);
    const label = t("daily_values");
    return (
        <details open>
            <summary>{label}</summary>
            <div className="comparison-daily-layout">
                {data.matched_days > 0 && data.requested_days > 1 && (
                    <DailyAccuracyChart days={data.days} />
                )}
                {lastPage > 0 && (
                    <div className="comparison-pages">
                        <p className="fine" role="status">
                            {t("daily_page", {
                                first: offset + 1,
                                last: end,
                                total: days.length,
                            })}
                        </p>
                        <div
                            className="button-group"
                            role="group"
                            aria-label={label}
                        >
                            <button
                                type="button"
                                className="button secondary"
                                aria-controls={tableId}
                                aria-disabled={currentPage === 0}
                                onClick={() => {
                                    if (currentPage > 0)
                                        setPage(currentPage - 1);
                                }}
                            >
                                {t("previous_page")}
                            </button>
                            <button
                                type="button"
                                className="button secondary"
                                aria-controls={tableId}
                                aria-disabled={currentPage === lastPage}
                                onClick={() => {
                                    if (currentPage < lastPage)
                                        setPage(currentPage + 1);
                                }}
                            >
                                {t("next_page")}
                            </button>
                        </div>
                    </div>
                )}
                <ScrollRegion label={label}>
                    <table className="comparison-values" id={tableId}>
                        <caption className="sr-only">{caption}</caption>
                        <thead>
                            <tr>
                                <th scope="col">{t("date")}</th>
                                <th scope="col">{t("measured_mwh")}</th>
                                <th scope="col">{t("shown_mwh")}</th>
                                {hasPlan && (
                                    <th scope="col">{t("plant_plan_mwh")}</th>
                                )}
                                <th scope="col">{t("error_mwh")}</th>
                                <th scope="col">{source("forecast_time")}</th>
                            </tr>
                        </thead>
                        <tbody>
                            {days.slice(offset, end).map((day) => (
                                <tr key={day.date}>
                                    <th scope="row">
                                        <ComparisonDate
                                            date={day.date}
                                            includeYear={includeYear}
                                            provisional={
                                                day.provisional_production
                                            }
                                        />
                                    </th>
                                    <td
                                        aria-label={
                                            day.measured_energy_mwh == null
                                                ? interval("data_unavailable")
                                                : undefined
                                        }
                                    >
                                        {format.rounded(
                                            day.measured_energy_mwh,
                                            "MWh",
                                        )}
                                    </td>
                                    <td
                                        aria-label={
                                            day.predicted_energy_mwh == null
                                                ? interval("data_unavailable")
                                                : undefined
                                        }
                                    >
                                        {format.rounded(
                                            day.predicted_energy_mwh,
                                            "MWh",
                                        )}
                                    </td>
                                    {hasPlan && (
                                        <td
                                            aria-label={
                                                day.plan_comparison
                                                    ?.planned_energy_mwh == null
                                                    ? interval(
                                                          "data_unavailable",
                                                      )
                                                    : undefined
                                            }
                                        >
                                            {format.rounded(
                                                day.plan_comparison
                                                    ?.planned_energy_mwh,
                                                "MWh",
                                            )}
                                        </td>
                                    )}
                                    <td
                                        aria-label={
                                            day.error_mwh == null
                                                ? interval("data_unavailable")
                                                : undefined
                                        }
                                    >
                                        {format.signed(day.error_mwh, 2)}
                                    </td>
                                    <ComparisonForecastTime
                                        date={day.date}
                                        slot={
                                            day.forecast_slot_at ??
                                            day.issue?.slot_at
                                        }
                                        timezone={data.timezone}
                                    />
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </ScrollRegion>
            </div>
        </details>
    );
}
