"use client";
import { useLocale, useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";

type Day = Pick<components["schemas"]["PerformanceDay"], "date" | "error_mwh">;

// The daily comparison table provides the chart's values for assistive technology.
export function DailyAccuracyChart({ days }: { days: readonly Day[] }) {
    const t = useTranslations("ForecastPerformance");
    const locale = useLocale();
    const { day: dayText, rounded } = useFormat();
    const compact = days.length <= 7;
    const shortDate = compact
        ? new Intl.DateTimeFormat(locale, {
              timeZone: "UTC",
              day: "numeric",
              month: "short",
          })
        : undefined;
    const entries = days.map(({ date, error_mwh }) => ({
        date,
        error: error_mwh == null ? null : Math.abs(error_mwh),
    }));
    const largest = Math.max(0, ...entries.map(({ error }) => error ?? 0)) || 1;
    const [first] = days;
    const last = days.at(-1);
    return (
        <div
            className={
                compact
                    ? "comparison-chart comparison-chart-compact"
                    : "comparison-chart"
            }
        >
            <div className="chart-title">
                <strong>{t("daily_error_title")}</strong>
                <span>MWh</span>
            </div>
            <div className="comparison-chart-scale" aria-hidden="true">
                <span>{rounded(largest, "MWh")}</span>
                <span>0</span>
            </div>
            <div
                className={
                    days.length > 50 ? "chart comparison-dense-chart" : "chart"
                }
                role="img"
                aria-label={t("daily_error_title")}
            >
                {entries.map(({ date, error }) => (
                    <div
                        key={date}
                        className={`chart-column ${error == null ? "missing" : ""}`}
                        title={t("daily_error_tooltip", {
                            date: dayText(date),
                            error: rounded(error, "MWh"),
                        })}
                    >
                        <div
                            style={{
                                height: `${((error ?? 0) / largest) * 100}%`,
                            }}
                        />
                    </div>
                ))}
            </div>
            <div className="chart-axis" aria-hidden="true">
                {shortDate ? (
                    entries.map(({ date, error }) => (
                        <div key={date}>
                            <time dateTime={date}>
                                {shortDate.format(new Date(date))}
                            </time>
                            <span className="comparison-chart-value">
                                {rounded(error, "MWh")}
                            </span>
                        </div>
                    ))
                ) : (
                    <>
                        <span>{first && dayText(first.date)}</span>
                        <span>{last && dayText(last.date)}</span>
                    </>
                )}
            </div>
        </div>
    );
}
