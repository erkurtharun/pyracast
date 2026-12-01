"use client";
import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import { useState } from "react";
import type { Forecast } from "@/lib/api";
import { CheckboxField } from "@/ui/form";
import {
    ForecastIntervals,
    type ForecastInterval as Interval,
} from "./forecast-intervals";
import { ForecastChart } from "./panel/forecast-chart";
import { ForecastSummary } from "./panel/forecast-summary";
import { ForecastUnavailable } from "./panel/forecast-unavailable";
import {
    chartIntervals,
    hourly,
    scenarioIntervals,
    type ForecastResult,
} from "./panel/model";

export function ForecastPanel({ forecast }: { forecast: Forecast }) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const [showFullDay, setShowFullDay] = useState(false);
    if (!forecast.result) return <ForecastUnavailable forecast={forecast} />;
    const scenario = forecast.outage_scenario ?? null;
    const diagnostic = forecast.production_diagnostic;
    const result: ForecastResult = forecast.result;
    const affectedRows: Interval[] = scenario?.result.intervals ?? [];
    const intervals: Interval[] = result.intervals ?? [];
    const allRows = scenarioIntervals(intervals, scenario && affectedRows);
    const rows = chartIntervals(allRows, showFullDay, result);
    const time = format.intervals(
        forecast.timezone,
        rows.map((row) => [row.start, row.end] as const),
    );
    const scenarioLabel = t("with_outages_title");
    return (
        <>
            <ForecastSummary
                forecast={forecast}
                result={result}
                scenario={scenario}
                diagnostic={diagnostic}
                affectedRows={affectedRows}
                rows={allRows}
            />
            <CheckboxField
                label={t("show_full_day")}
                checked={showFullDay}
                onChange={setShowFullDay}
            />
            {rows.length > 0 && (
                <>
                    <ForecastChart
                        rows={rows}
                        scenario={Boolean(scenario)}
                        scenarioLabel={scenarioLabel}
                        time={time}
                    />
                    <ForecastIntervals
                        rows={rows}
                        scenarioLabel={scenario ? scenarioLabel : undefined}
                        label={
                            hourly(result, intervals)
                                ? t("hourly_values")
                                : t("half_hourly_values")
                        }
                        formatTime={time}
                    />
                </>
            )}
        </>
    );
}
