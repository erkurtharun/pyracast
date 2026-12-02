"use client";
import { useTranslations } from "next-intl";
import { ScrollRegion } from "@/ui/scroll-region";

import {
    useEffect,
    useEffectEvent,
    useId,
    useRef,
    useState,
    type SubmitEvent,
} from "react";
import type { PlantScope } from "@/lib/api";
import { useApiQuery, type Loaded } from "@/lib/api/query";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import type { PlantAddress } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { ControlField } from "@/ui/form";
import { Resource } from "@/ui/resource";
import { useCodeLabel } from "@/ui/vocabulary";
import { Notice, Stat, Tag } from "@/ui/ui";
import { CsvDownload } from "@/ui/csv-download";
import { DailyAccuracyChart } from "./daily-accuracy-chart";
import { useShownDays } from "@/features/plant/shown-days";
import { useExportPlant } from "@/ui/export-plant";
import { hourlyPerformanceExport, performanceExport } from "@/lib/exports";
import { ComparisonDate } from "./comparison-date";
import { ForecastTimeControl } from "./forecast-time";
import { shiftDay } from "./date-bounds";
import { HourlyComparison } from "./hourly-comparison";

type Performance = components["schemas"]["PerformanceOutput"];

export function ForecastPerformance({
    scope,
    timezone,
    address,
    show,
    replaceCurrent,
    navigationPending,
    keep,
}: {
    scope: PlantScope;
    timezone: string;
    address: PlantAddress;
    show: (next: PlantAddress) => void;
    replaceCurrent: (next: PlantAddress) => boolean;
    navigationPending: boolean;
    keep: (next: PlantAddress) => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const choice = useTranslations("DataSource");
    const format = useFormat();
    const limitId = useId();
    const showButton = useRef<HTMLButtonElement>(null);
    const timePicker = useRef<HTMLDivElement>(null);
    const { start: first, end: last, time } = address;
    const today = plantDay(timezone);
    const earliest = shiftDay(today, -366);
    const latest = shiftDay(today, -1);
    const shownStart = first ?? shiftDay(today, -30);
    const shownEnd = last ?? latest;
    const rangeKey = `${shownStart}/${shownEnd}`;
    const [draft, setDraft] = useState({
        rangeKey,
        start: shownStart,
        end: shownEnd,
    });
    if (draft.rangeKey !== rangeKey) {
        setDraft({ rangeKey, start: shownStart, end: shownEnd });
    }
    const { start, end } = draft;
    const startLimit = end.length === 10 ? shiftDay(end, -89) : earliest;
    const endLimit =
        start.length === 10 && start <= latest ? shiftDay(start, 89) : latest;
    const resource = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/performance/",
        {
            path: scope,
            query: { start_date: first, end_date: last, forecast_time: time },
        },
    );
    const { data } = resource;
    useShownDays(data?.start_date, data?.end_date);
    const [lastTimes, setLastTimes] = useState<string[]>([]);
    if (data?.forecast_times && data.forecast_times !== lastTimes) {
        setLastTimes(data.forecast_times);
    }
    const times = data?.forecast_times ?? lastTimes;
    const choices = (
        time && !times.includes(time) ? [...times, time] : times
    ).map((clock) => ({ value: clock, label: clock }));
    const rangeRefused = resource.invalidFields.some(
        (field) => field === "start_date" || field === "end_date",
    );
    const timeRefused = resource.invalidFields.includes("forecast_time");
    const reset = useEffectEvent(() => {
        if (rangeRefused && first && last)
            replaceCurrent({
                start: undefined,
                end: undefined,
                time: undefined,
                day: undefined,
            });
        else if (timeRefused && time !== undefined)
            replaceCurrent({ time: undefined });
    });
    useEffect(() => {
        if (!navigationPending) reset();
    }, [first, last, time, rangeRefused, timeRefused, navigationPending]);
    const matched = data?.days.filter((day) => day.status === "matched") ?? [];
    const closest =
        data?.forecast_time == null &&
        matched.length > 0 &&
        matched.every((day) => day.rule === "closest_to_production");
    function load(event: SubmitEvent) {
        event.preventDefault();
        show({ start, end, day: undefined });
    }
    function chooseTime(next: string) {
        if (
            next === "" &&
            times.length < 2 &&
            timePicker.current?.contains(document.activeElement)
        )
            showButton.current?.focus();
        show({
            start: first ?? data?.start_date,
            end: last ?? data?.end_date,
            time: next || undefined,
        });
    }
    return (
        <section className="panel">
            <div className="section-heading">
                <div className="button-group">
                    <h2>{t("production_comparison")}</h2>
                    {closest && <Tag phrase>{choice("closest_recent")}</Tag>}
                </div>
            </div>
            {data && (
                <p className="fine">
                    {t("date_range", {
                        start: format.day(data.start_date),
                        end: format.day(data.end_date),
                    })}
                </p>
            )}
            <form className="forecast-controls" onSubmit={load}>
                <ControlField label={t("start_date")}>
                    <input
                        type="date"
                        required
                        value={start}
                        min={startLimit > earliest ? startLimit : earliest}
                        max={end}
                        aria-describedby={limitId}
                        onChange={(event) =>
                            setDraft({ ...draft, start: event.target.value })
                        }
                    />
                </ControlField>
                <ControlField label={t("end_date")}>
                    <input
                        type="date"
                        required
                        value={end}
                        min={start}
                        max={endLimit < latest ? endLimit : latest}
                        aria-describedby={limitId}
                        onChange={(event) =>
                            setDraft({ ...draft, end: event.target.value })
                        }
                    />
                </ControlField>
                <button
                    ref={showButton}
                    className="button secondary"
                    type="submit"
                >
                    {t("load_performance")}
                </button>
                <p className="fine" id={limitId}>
                    {t("range_limit")}
                </p>
            </form>
            {(times.length > 1 || time !== undefined) && (
                <div className="comparison-time" ref={timePicker}>
                    <ForecastTimeControl
                        choices={choices}
                        value={time}
                        onChoose={chooseTime}
                    />
                </div>
            )}
            <PerformanceResults
                resource={resource}
                matched={matched}
                selectedDay={address.day}
                onChooseDay={(day) => keep({ day })}
            />
        </section>
    );
}

function PerformanceResults({
    resource,
    matched,
    selectedDay,
    onChooseDay,
}: {
    resource: Loaded<Performance>;
    matched: Performance["days"];
    selectedDay?: string;
    onChooseDay: (day: string) => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const choice = useTranslations("DataSource");
    const plant = useExportPlant();
    const format = useFormat();
    const exportMode = {
        mode: choice("automatic"),
        time: resource.data?.forecast_time ?? undefined,
    };
    const energy = (value: number | null | undefined) =>
        format.rounded(value, "MWh");
    const reasonLabel = useCodeLabel("ForecastPerformance.reasons");
    const provisional = matched.some((day) => day.provisional_production);
    const hourlyDays = matched
        .filter((day) => day.hours.length > 0)
        .toReversed();
    const notCompared =
        (resource.data?.requested_days ?? 0) -
        (resource.data?.matched_days ?? 0);
    const unavailableDates = t("unavailable_dates", { count: notCompared });
    const missingReasons = new Map<string, string[]>();
    for (const day of resource.data?.days ?? []) {
        if (day.status === "matched") continue;
        const unavailable = t("production_or_reference_data_is_unavailable");
        const reason = day.reason
            ? reasonLabel(day.reason, unavailable)
            : unavailable;
        missingReasons.set(reason, [
            ...(missingReasons.get(reason) ?? []),
            format.day(day.date),
        ]);
    }
    return (
        <>
            <Resource resource={resource} loading={t("loading_performance")}>
                {(data) => (
                    <>
                        {provisional && (
                            <p className="fine">
                                {t(
                                    "_includes_provisional_reported_production_meter_boundary",
                                )}
                            </p>
                        )}
                        {data.matched_days > 0 && (
                            <>
                                <div className="stats">
                                    <Stat
                                        label={t("relative_error")}
                                        value={format.percent(
                                            data.relative_error,
                                        )}
                                    />
                                    <Stat
                                        label={t("matched_days")}
                                        value={data.matched_days}
                                    />
                                </div>
                                <div className="stats">
                                    <Stat
                                        label={t("daylight_energy_error")}
                                        value={energy(data.daily_mae_mwh)}
                                        unit="MWh"
                                    />
                                    <DifferenceStat
                                        label={t("daylight_energy_bias")}
                                        value={format.signed(
                                            data.daily_bias_mwh,
                                            2,
                                        )}
                                        meaning={(direction) =>
                                            t("difference_meaning", {
                                                direction,
                                            })
                                        }
                                    />
                                </div>
                            </>
                        )}
                        {hourlyDays.length > 0 && (
                            <div className="stats">
                                <Stat
                                    label={t("hourly_error")}
                                    value={energy(data.hourly_mae_mwh)}
                                    unit="MWh"
                                />
                                <Stat
                                    label={t("matched_hours")}
                                    value={data.matched_hours}
                                />
                            </div>
                        )}
                        {data.matched_days === 0 && (
                            <Notice>
                                {t(
                                    data.forecast_time == null &&
                                        !data.days.some(
                                            (day) =>
                                                day.issue ||
                                                day.reason ===
                                                    "invalid_forecast_data",
                                        )
                                        ? "no_forecast_to_compare"
                                        : "no_complete_production_and_reference_pairs_are",
                                )}
                            </Notice>
                        )}
                        {missingReasons.size > 0 && (
                            <details open={data.matched_days === 0}>
                                <summary>{unavailableDates}</summary>
                                <ul>
                                    {[...missingReasons].map(
                                        ([reason, dates]) => (
                                            <li key={reason}>
                                                {t("reason_dates", {
                                                    reason,
                                                    dates: dates.join(", "),
                                                })}
                                            </li>
                                        ),
                                    )}
                                </ul>
                            </details>
                        )}
                        <div className="toolbar">
                            <div className="button-group">
                                <CsvDownload
                                    label={t("download_daily")}
                                    build={() =>
                                        performanceExport(
                                            plant,
                                            data,
                                            t("file"),
                                            exportMode,
                                        )
                                    }
                                />
                                {hourlyDays.length > 0 && (
                                    <CsvDownload
                                        label={t("download_hourly")}
                                        build={() =>
                                            hourlyPerformanceExport(
                                                plant,
                                                data,
                                                t("hourly_file"),
                                                exportMode,
                                            )
                                        }
                                    />
                                )}
                            </div>
                        </div>
                        <HourlyComparison
                            days={hourlyDays}
                            timezone={data.timezone}
                            selected={selectedDay}
                            onChoose={onChooseDay}
                        />
                        {matched.length > 0 && (
                            <details open>
                                <summary>
                                    {t("daily_comparison", {
                                        count: matched.length,
                                    })}
                                </summary>
                                <DailyAccuracyChart days={matched} />
                                <ScrollRegion label={t("matched_days")}>
                                    <table className="comparison-values">
                                        <caption className="sr-only">
                                            {t("date_range", {
                                                start: format.day(
                                                    data.start_date,
                                                ),
                                                end: format.day(data.end_date),
                                            })}
                                        </caption>
                                        <thead>
                                            <tr>
                                                <th scope="col">{t("date")}</th>
                                                <th scope="col">
                                                    {t("measured_mwh")}
                                                </th>
                                                <th scope="col">
                                                    {t("shown_mwh")}
                                                </th>
                                                <th scope="col">
                                                    {t("error_mwh")}
                                                </th>
                                            </tr>
                                        </thead>
                                        <tbody>
                                            {matched.map((day) => (
                                                <tr key={day.date}>
                                                    <td>
                                                        <ComparisonDate
                                                            day={day}
                                                            timezone={
                                                                data.timezone
                                                            }
                                                        />
                                                    </td>
                                                    <td>
                                                        {energy(
                                                            day.measured_energy_mwh,
                                                        )}
                                                    </td>
                                                    <td>
                                                        {energy(
                                                            day.predicted_energy_mwh,
                                                        )}
                                                    </td>
                                                    <td>
                                                        {format.signed(
                                                            day.error_mwh,
                                                            2,
                                                        )}
                                                    </td>
                                                </tr>
                                            ))}
                                        </tbody>
                                    </table>
                                </ScrollRegion>
                            </details>
                        )}
                    </>
                )}
            </Resource>
        </>
    );
}

function DifferenceStat({
    label,
    value,
    meaning,
}: {
    label: string;
    value: string;
    meaning: (direction: "high" | "low") => string;
}) {
    const direction = value.startsWith("+")
        ? "high"
        : value.startsWith("−")
          ? "low"
          : null;
    return (
        <Stat
            label={label}
            value={value}
            unit="MWh"
            note={direction ? meaning(direction) : undefined}
        />
    );
}
