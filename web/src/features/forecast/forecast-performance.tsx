"use client";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { useApiQuery, type Loaded } from "@/lib/api/query";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import type { PlantAddress } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { Resource } from "@/ui/resource";
import { useCodeLabel } from "@/ui/vocabulary";
import { Notice, Stat } from "@/ui/ui";
import { useShownDays } from "@/features/plant/shown-days";
import { ComparisonPeriod } from "./comparison-period";
import { ComparisonExport } from "./comparison-export";
import { DailyComparison } from "./daily-comparison";
import { ForecastTimeControl } from "./forecast-time";
import { shiftDay } from "./date-bounds";
import { HourlyComparison } from "./hourly-comparison";

const PlantPlanComparison = dynamic(() =>
    import("./plant-plan-comparison").then(
        (module) => module.PlantPlanComparison,
    ),
);

type Performance = components["schemas"]["PerformanceOutput"];
type Day = Performance["days"][number];

function hasHourlyValues(day: Day, hasPlan: boolean) {
    return (
        day.hours.length > 0 || (hasPlan && !!day.plan_comparison?.hours.length)
    );
}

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
    const periodPicker = useRef<HTMLSelectElement>(null);
    const timePicker = useRef<HTMLDivElement>(null);
    const { start: first, end: last, time } = address;
    const latest = shiftDay(plantDay(timezone), -1);
    const period = first && last ? { start: first, end: last } : undefined;
    const resource = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/performance/",
        {
            path: scope,
            query: {
                start_date: first,
                end_date: last,
                forecast_time: time,
                plan_mode: "automatic",
            },
        },
    );
    const { data } = resource;
    const summary = data?.plan_comparison;
    const plan =
        summary?.source === "epias_first_kgup" &&
        summary.availability !== "not_applicable"
            ? summary
            : undefined;
    const hasPlan = plan?.availability === "available";
    const hourlyDays =
        data?.days
            .filter((day) => hasHourlyValues(day, hasPlan))
            .toReversed() ?? [];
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
    function chooseTime(next: string) {
        if (
            next === "" &&
            times.length < 2 &&
            timePicker.current?.contains(document.activeElement)
        )
            periodPicker.current?.focus();
        show({
            start: first ?? data?.start_date,
            end: last ?? data?.end_date,
            time: next || undefined,
        });
    }
    const timeControl = (period || data) &&
        (times.length > 1 || time !== undefined) && (
            <div className="comparison-time" ref={timePicker}>
                <ForecastTimeControl
                    choices={choices}
                    value={time}
                    onChoose={chooseTime}
                />
            </div>
        );
    return (
        <section className="panel">
            <div className="section-heading">
                <h2>{t("production_comparison")}</h2>
            </div>
            <ComparisonPeriod
                period={period}
                defaultDay={data?.end_date ?? latest}
                latest={latest}
                picker={periodPicker}
                onChoose={(next) =>
                    show({
                        start: next?.start,
                        end: next?.end,
                        day: undefined,
                        time: undefined,
                    })
                }
            >
                {timeControl}
                {data &&
                    (hourlyDays.length > 0 ||
                        data.days.some(
                            (day) =>
                                day.measured_energy_mwh != null ||
                                day.predicted_energy_mwh != null,
                        )) && (
                        <ComparisonExport
                            key={`${data.start_date}/${data.end_date}/${data.forecast_time ?? ""}`}
                            scope={scope}
                            data={data}
                            unavailable={navigationPending}
                        />
                    )}
            </ComparisonPeriod>
            <PerformanceResults
                resource={resource}
                plan={plan}
                hourlyDays={hourlyDays}
                selectedDay={address.day}
                onChooseDay={(day) => keep({ day })}
            />
        </section>
    );
}

function PerformanceResults({
    resource,
    plan,
    hourlyDays,
    selectedDay,
    onChooseDay,
}: {
    resource: Loaded<Performance>;
    plan?: Performance["plan_comparison"];
    hourlyDays: readonly Day[];
    selectedDay?: string;
    onChooseDay: (day: string) => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const data = resource.data;
    const dates =
        data &&
        (data.start_date === data.end_date
            ? format.day(data.start_date)
            : t("date_range", {
                  start: format.day(data.start_date),
                  end: format.day(data.end_date),
              }));
    const single = data?.requested_days === 1 ? data.days[0] : undefined;
    const hasPlan = plan?.availability === "available";
    const slot = single?.forecast_slot_at ?? single?.issue?.slot_at;
    const planTotal = hasPlan
        ? single?.plan_comparison?.planned_energy_mwh
        : undefined;
    const matchedDays = (data?.matched_days ?? 0) > 0;
    const matchedHours = (data?.matched_hours ?? 0) > 0;
    const showPlanTotal =
        single && hasPlan && (matchedDays || planTotal != null);
    const energyStat = (label: string, value: number | null | undefined) => (
        <Stat label={label} value={format.rounded(value, "MWh")} unit="MWh" />
    );
    const reasonLabel = useCodeLabel("ForecastPerformance.reasons");
    const days = data?.days ?? [];
    const provisional = days.some(
        (day) =>
            day.provisional_production ||
            (hasPlan &&
                day.plan_comparison?.hours.some(
                    (hour) => hour.provisional_production,
                )),
    );
    const notCompared = (data?.requested_days ?? 0) - (data?.matched_days ?? 0);
    const unavailableDates = t("unavailable_dates", { count: notCompared });
    const missingReasons = new Map<string, string[]>();
    for (const day of days) {
        if (day.status === "matched") continue;
        const unavailable = t("production_or_reference_data_is_unavailable");
        const reason = day.reason
            ? reasonLabel(day.reason, unavailable)
            : unavailable;
        const dates = missingReasons.get(reason) ?? [];
        dates.push(format.day(day.date));
        missingReasons.set(reason, dates);
    }
    const soleReason =
        data?.matched_days === 0 && missingReasons.size === 1
            ? missingReasons.keys().next().value
            : undefined;
    return (
        <>
            <div className="comparison-result-bar">
                <p className="fine" role="status">
                    {dates && (
                        <span className="comparison-result-dates">{dates}</span>
                    )}
                    {data && slot && (
                        <time
                            className="comparison-result-time"
                            dateTime={slot}
                        >
                            {t("forecast_time_value", {
                                reference: format.time(slot, data.timezone),
                            })}
                        </time>
                    )}
                </p>
            </div>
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
                        {(matchedHours || matchedDays || showPlanTotal) && (
                            <div className="stats comparison-metrics">
                                {matchedHours && (
                                    // For one-hour intervals, the mean energy error in MWh equals the mean power error in MW.
                                    <Stat
                                        label={t("hourly_error")}
                                        value={format.rounded(
                                            data.hourly_mae_mwh,
                                            "MW",
                                        )}
                                        unit="MW"
                                        note={t("compared_hours", {
                                            count: data.matched_hours,
                                        })}
                                    />
                                )}
                                {matchedDays &&
                                    data.daily_energy_difference_ratio !==
                                        undefined && (
                                        <Stat
                                            label={t("daily_error_rate")}
                                            value={energyDifferencePercent(
                                                data.daily_energy_difference_ratio,
                                                format.percent,
                                            )}
                                        />
                                    )}
                                {single && matchedDays && (
                                    <>
                                        {energyStat(
                                            t("daily_actual"),
                                            single.measured_energy_mwh,
                                        )}
                                        {energyStat(
                                            t("daily_forecast"),
                                            single.predicted_energy_mwh,
                                        )}
                                    </>
                                )}
                                {showPlanTotal &&
                                    energyStat(t("plant_plan"), planTotal)}
                                {single && matchedDays && (
                                    <Stat
                                        label={t("daily_difference")}
                                        value={format.signed(
                                            single.error_mwh,
                                            2,
                                        )}
                                        unit="MWh"
                                    />
                                )}
                                {!single && matchedDays && (
                                    <>
                                        <Stat
                                            label={t("matched_days")}
                                            value={data.matched_days}
                                        />
                                        {energyStat(
                                            t("daylight_energy_error"),
                                            data.daily_mae_mwh,
                                        )}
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
                                    </>
                                )}
                            </div>
                        )}
                        {plan && (
                            <PlantPlanComparison
                                summary={plan}
                                days={data.days}
                                timezone={data.timezone}
                                daySlot={slot}
                            />
                        )}
                        {soleReason ? (
                            <Notice>{soleReason}</Notice>
                        ) : (
                            missingReasons.size > 0 && (
                                <details open={!matchedDays}>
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
                            )
                        )}
                        {!single && (
                            <DailyComparison
                                key={`${data.start_date}/${data.end_date}/${data.forecast_time ?? ""}`}
                                data={data}
                                hasPlan={hasPlan}
                                caption={dates ?? ""}
                            />
                        )}
                        <HourlyComparison
                            key={`${data.start_date}/${data.end_date}`}
                            days={hourlyDays}
                            single={!!single}
                            hasPlan={hasPlan}
                            timezone={data.timezone}
                            selected={selectedDay}
                            onChoose={onChooseDay}
                        />
                    </>
                )}
            </Resource>
        </>
    );
}

function energyDifferencePercent(
    ratio: number | null,
    percent: (value: number | null, digits: number) => string,
): string {
    if (ratio !== null && ratio > 0 && ratio < 0.001)
        return `<${percent(0.001, 1)}`;
    if (ratio !== null && ratio > 0.999 && ratio < 1)
        return `>${percent(0.999, 1)}`;
    return percent(ratio, 1);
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
