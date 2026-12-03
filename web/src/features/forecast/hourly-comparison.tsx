import { useTranslations } from "next-intl";
import { useCallback, useRef, type Ref } from "react";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { Select } from "@/ui/form";
import { ScrollRegion } from "@/ui/scroll-region";
import { Stat } from "@/ui/ui";
import { ComparisonDate } from "./comparison-date";

type Day = components["schemas"]["PerformanceDay"];

export function HourlyComparison({
    days,
    timezone,
    selected,
    open,
    error,
    matchedHours,
    onChoose,
}: {
    days: readonly Day[];
    timezone: string;
    selected?: string;
    open: boolean;
    error: number | null | undefined;
    matchedHours: number;
    onChoose: (date: string) => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const moveFocus = useRef(false);
    const focusTable = useCallback((table: HTMLTableElement | null) => {
        if (table && moveFocus.current) {
            moveFocus.current = false;
            table.focus();
        }
    }, []);
    const [latest] = days;
    if (!latest) return null;

    const date = selected ?? latest.date;
    const day = days.find((entry) => entry.date === date);
    return (
        <details open={open}>
            <summary>{t("hourly_comparison")}</summary>
            <div className="stats comparison-hourly-metrics">
                <Stat
                    label={t("hourly_error")}
                    value={format.rounded(error, "MWh")}
                    unit="MWh"
                />
                <Stat label={t("matched_hours")} value={matchedHours} />
            </div>
            {(days.length > 1 || !day) && (
                <div className="forecast-time">
                    <Select
                        label={t("day")}
                        value={date}
                        onChange={(event) => {
                            moveFocus.current = days.length === 1;
                            onChoose(event.target.value);
                        }}
                    >
                        {!day && (
                            <option value={date} disabled>
                                {format.day(date)}
                            </option>
                        )}
                        {days.map((entry) => (
                            <option key={entry.date} value={entry.date}>
                                {format.day(entry.date)}
                            </option>
                        ))}
                    </Select>
                </div>
            )}
            {day ? (
                <HourlyTable
                    day={day}
                    timezone={timezone}
                    tableRef={focusTable}
                />
            ) : (
                <p className="fine">
                    {t("no_hourly_day", { date: format.day(date) })}
                </p>
            )}
        </details>
    );
}

function HourlyTable({
    day,
    timezone,
    tableRef,
}: {
    day: Day;
    timezone: string;
    tableRef: Ref<HTMLTableElement>;
}) {
    const t = useTranslations("ForecastPerformance");
    const interval = useTranslations("ForecastIntervals");
    const format = useFormat();
    const clock = format.intervals(
        timezone,
        day.hours.map(({ start, end }) => [start, end]),
    );
    const missing = day.hours.some(({ error_mwh }) => error_mwh === null);
    const cell = (value: string) =>
        value === MISSING ? (
            <>
                <span aria-hidden="true">{MISSING}</span>
                <span className="sr-only">{interval("data_unavailable")}</span>
            </>
        ) : (
            value
        );

    return (
        <>
            <ScrollRegion label={t("hourly_comparison")}>
                <table
                    className="comparison-values"
                    ref={tableRef}
                    tabIndex={-1}
                >
                    <caption>
                        <ComparisonDate day={day} timezone={timezone} />
                    </caption>
                    <thead>
                        <tr>
                            <th scope="col">{interval("time_interval")}</th>
                            <th scope="col">{t("measured_mwh")}</th>
                            <th scope="col">{t("shown_mwh")}</th>
                            <th scope="col">{t("error_mwh")}</th>
                        </tr>
                    </thead>
                    <tbody>
                        {day.hours.map((hour) => (
                            <tr key={hour.start}>
                                <th scope="row">
                                    <time dateTime={hour.start}>
                                        {clock(hour.start)}
                                    </time>
                                    {"–"}
                                    <wbr />
                                    <time dateTime={hour.end}>
                                        {clock(hour.end)}
                                    </time>
                                </th>
                                <td>
                                    {cell(
                                        format.rounded(
                                            hour.measured_energy_mwh,
                                            "MWh",
                                        ),
                                    )}
                                </td>
                                <td>
                                    {cell(
                                        format.rounded(
                                            hour.predicted_energy_mwh,
                                            "MWh",
                                        ),
                                    )}
                                </td>
                                <td>
                                    {cell(format.signed(hour.error_mwh, 2))}
                                </td>
                            </tr>
                        ))}
                    </tbody>
                </table>
            </ScrollRegion>
            {missing && (
                <p className="fine">{interval("_data_unavailable_not_zero")}</p>
            )}
        </>
    );
}
