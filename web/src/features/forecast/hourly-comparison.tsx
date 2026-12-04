import { useTranslations } from "next-intl";
import { useCallback, useRef, type Ref } from "react";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { Select } from "@/ui/form";
import { ScrollRegion } from "@/ui/scroll-region";

type Day = components["schemas"]["PerformanceDay"];
type Hour = Omit<Day["hours"][number], "provisional_production"> & {
    planned_energy_mwh: number | null;
};
type Interval = Pick<Hour, "start" | "end">;

function intervalKey({ start, end }: Interval) {
    return `${Date.parse(start)}/${Date.parse(end)}`;
}

function comparisonHours(day: Day, hasPlan: boolean) {
    const hours = new Map<string, Hour>(
        day.hours.map((hour) => [
            intervalKey(hour),
            { ...hour, planned_energy_mwh: null },
        ]),
    );
    const plannedHours = hasPlan && day.plan_comparison?.hours;
    if (!plannedHours) return [...hours.values()];

    for (const planned of plannedHours) {
        const key = intervalKey(planned);
        const hour = hours.get(key);
        hours.set(key, {
            start: planned.start,
            end: planned.end,
            measured_energy_mwh:
                hour?.measured_energy_mwh ?? planned.actual_energy_mwh,
            predicted_energy_mwh: hour?.predicted_energy_mwh ?? null,
            error_mwh: hour?.error_mwh ?? null,
            planned_energy_mwh: planned.planned_energy_mwh,
        });
    }
    return [...hours.values()].sort(
        (left, right) => Date.parse(left.start) - Date.parse(right.start),
    );
}

export function HourlyComparison({
    days,
    single,
    hasPlan,
    timezone,
    selected,
    onChoose,
}: {
    days: readonly Day[];
    single: boolean;
    hasPlan: boolean;
    timezone: string;
    selected?: string;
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
        <details open>
            <summary>{t("hourly_comparison")}</summary>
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
                    single={single}
                    hasPlan={hasPlan}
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
    single,
    hasPlan,
    timezone,
    tableRef,
}: {
    day: Day;
    single: boolean;
    hasPlan: boolean;
    timezone: string;
    tableRef: Ref<HTMLTableElement>;
}) {
    const t = useTranslations("ForecastPerformance");
    const interval = useTranslations("ForecastIntervals");
    const format = useFormat();
    const slot = single ? null : (day.forecast_slot_at ?? day.issue?.slot_at);
    const hours = comparisonHours(day, hasPlan);
    const clock = format.intervals(
        timezone,
        hours.map(({ start, end }) => [start, end]),
    );
    const missing = hours.some(
        (hour) =>
            hour.error_mwh === null ||
            (hasPlan && hour.planned_energy_mwh === null),
    );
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
                    <caption className={single ? "sr-only" : undefined}>
                        <time dateTime={day.date}>{format.day(day.date)}</time>
                        {slot && (
                            <div className="fine">
                                <time dateTime={slot}>
                                    {t("forecast_time_value", {
                                        reference: format.time(slot, timezone),
                                    })}
                                </time>
                            </div>
                        )}
                    </caption>
                    <thead>
                        <tr>
                            <th scope="col">{interval("time_interval")}</th>
                            <th scope="col">{t("measured_mwh")}</th>
                            <th scope="col">{t("shown_mwh")}</th>
                            {hasPlan && (
                                <th scope="col">{t("plant_plan_mwh")}</th>
                            )}
                            <th scope="col">{t("error_mwh")}</th>
                        </tr>
                    </thead>
                    <tbody>
                        {hours.map((hour) => (
                            <tr key={intervalKey(hour)}>
                                <th className="comparison-interval" scope="row">
                                    <time dateTime={hour.start}>
                                        {clock(hour.start)}
                                    </time>
                                    {"–"}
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
                                {hasPlan && (
                                    <td>
                                        {cell(
                                            format.rounded(
                                                hour.planned_energy_mwh,
                                                "MWh",
                                            ),
                                        )}
                                    </td>
                                )}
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
