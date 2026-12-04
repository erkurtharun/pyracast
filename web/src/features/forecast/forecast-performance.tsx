"use client";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import {
    useEffect,
    useEffectEvent,
    useId,
    useRef,
    useState,
    type ReactNode,
} from "react";
import type { PlantScope } from "@/lib/api";
import { useApiQuery, type Loaded } from "@/lib/api/query";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import type { PlantAddress } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { Select } from "@/ui/form";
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

export function ForecastPerformance({
    scope,
    timezone,
    address,
    show,
    replaceCurrent,
    navigationPending,
    keep,
    planAction,
}: {
    scope: PlantScope;
    timezone: string;
    address: PlantAddress;
    show: (next: PlantAddress) => void;
    replaceCurrent: (next: PlantAddress) => boolean;
    navigationPending: boolean;
    keep: (next: PlantAddress) => void;
    planAction?: ReactNode;
}) {
    const t = useTranslations("ForecastPerformance");
    const periodPicker = useRef<HTMLSelectElement>(null);
    const timePicker = useRef<HTMLDivElement>(null);
    const { start: first, end: last, time } = address;
    const latest = shiftDay(plantDay(timezone), -1);
    const period = { start: first ?? latest, end: last ?? latest };
    const resource = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/performance/",
        {
            path: scope,
            query: {
                start_date: first,
                end_date: last,
                forecast_time: time,
                plan_mode: address.planMode,
                plan_source: address.planSource,
            },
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
    const hasPlan = (data?.plan_comparison?.planned_hours ?? 0) > 0;
    const timeControl = (times.length > 1 || time !== undefined) && (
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
                {planAction}
            </div>
            <ComparisonPeriod
                period={period}
                latest={latest}
                picker={periodPicker}
                onChoose={(next) =>
                    show({ ...next, day: undefined, time: undefined })
                }
            >
                <div className="comparison-plan-source">
                    <Select
                        label={t("plan_source")}
                        value={
                            address.planSource ??
                            data?.plan_comparison?.source ??
                            "epias_first_kgup"
                        }
                        onChange={(event) =>
                            show({
                                planSource:
                                    event.target.value === "company"
                                        ? "company"
                                        : "epias_first_kgup",
                            })
                        }
                    >
                        <option value="epias_first_kgup">
                            {t("official_plan")}
                        </option>
                        <option value="company">{t("company_plan")}</option>
                    </Select>
                </div>
                {!hasPlan && timeControl}
                {data && (
                    <ComparisonExport
                        key={`${data.start_date}/${data.end_date}/${data.forecast_time ?? ""}/${data.plan_comparison?.mode ?? ""}/${data.plan_comparison?.source ?? ""}`}
                        scope={scope}
                        data={data}
                        unavailable={navigationPending}
                    />
                )}
            </ComparisonPeriod>
            <PerformanceResults
                resource={resource}
                historyTime={hasPlan && timeControl}
                onPlanMode={(planMode) => show({ planMode })}
                selectedDay={address.day}
                onChooseDay={(day) => keep({ day })}
            />
        </section>
    );
}

function PerformanceResults({
    resource,
    historyTime,
    onPlanMode,
    selectedDay,
    onChooseDay,
}: {
    resource: Loaded<Performance>;
    historyTime: ReactNode;
    onPlanMode: (mode: PlantAddress["planMode"]) => void;
    selectedDay?: string;
    onChooseDay: (day: string) => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const [historyOpen, setHistoryOpen] = useState<boolean>();
    const focusMode = useRef<string | null>(null);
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
    const hasPlan = (data?.plan_comparison?.planned_hours ?? 0) > 0;
    const History = hasPlan ? "details" : "div";
    const slot =
        !hasPlan && (single?.forecast_slot_at ?? single?.issue?.slot_at);
    const ratio = data?.matched_days
        ? data.daily_energy_difference_ratio
        : undefined;
    const ratioStat = ratio !== undefined && (
        <ForecastErrorRate ratio={ratio} />
    );
    const energy = (value: number | null | undefined) =>
        format.rounded(value, "MWh");
    const reasonLabel = useCodeLabel("ForecastPerformance.reasons");
    const days = data?.days ?? [];
    const provisional = days.some((day) => day.provisional_production);
    const hourlyDays = days.filter((day) => day.hours.length > 0).toReversed();
    const hasDailyValues = days.some(
        (day) =>
            day.measured_energy_mwh != null || day.predicted_energy_mwh != null,
    );
    const notCompared =
        (resource.data?.requested_days ?? 0) -
        (resource.data?.matched_days ?? 0);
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
                            {format.time(slot, data.timezone)}
                        </time>
                    )}
                </p>
            </div>
            <Resource resource={resource} loading={t("loading_performance")}>
                {(data) => (
                    <>
                        {hasPlan ? (
                            <PlantPlanComparison
                                data={data}
                                onPlanMode={(mode) => {
                                    focusMode.current = mode ?? "live";
                                    onPlanMode(mode);
                                }}
                                modeRef={(select) => {
                                    if (
                                        select &&
                                        select.value === focusMode.current
                                    ) {
                                        if (
                                            document.activeElement ===
                                            document.body
                                        )
                                            select.focus();
                                        focusMode.current = null;
                                    }
                                }}
                            />
                        ) : (
                            data.plan_comparison && (
                                <p className="fine">
                                    {t(
                                        data.plan_comparison.source ===
                                            "company"
                                            ? "plan_missing"
                                            : data.plan_comparison
                                                    .availability ===
                                                "missing_mapping"
                                              ? "official_plan_missing_mapping"
                                              : "official_plan_missing",
                                    )}
                                </p>
                            )
                        )}
                        <History
                            open={
                                hasPlan
                                    ? (historyOpen ??
                                      (selectedDay !== undefined ||
                                          data.forecast_time != null))
                                    : undefined
                            }
                            onToggle={
                                hasPlan
                                    ? (event) => {
                                          if (
                                              event.target ===
                                              event.currentTarget
                                          )
                                              setHistoryOpen(
                                                  event.newState === "open",
                                              );
                                      }
                                    : undefined
                            }
                        >
                            {hasPlan && (
                                <summary>
                                    {t("forecast_history_comparison")}
                                </summary>
                            )}
                            {historyTime}
                            {provisional && (
                                <p className="fine">
                                    {t(
                                        "_includes_provisional_reported_production_meter_boundary",
                                    )}
                                </p>
                            )}
                            {single &&
                                (single.measured_energy_mwh != null ||
                                    single.predicted_energy_mwh != null) && (
                                    <div
                                        className={`stats ${ratioStat ? "comparison-metrics" : "comparison-totals"}`}
                                    >
                                        <Stat
                                            label={t("daily_actual")}
                                            value={energy(
                                                single.measured_energy_mwh,
                                            )}
                                            unit="MWh"
                                        />
                                        <Stat
                                            label={t("daily_forecast")}
                                            value={energy(
                                                single.predicted_energy_mwh,
                                            )}
                                            unit="MWh"
                                        />
                                        <Stat
                                            label={t("daily_difference")}
                                            value={format.signed(
                                                single.error_mwh,
                                                2,
                                            )}
                                            unit="MWh"
                                        />
                                        {ratioStat}
                                    </div>
                                )}
                            {!single && data.matched_days > 0 && (
                                <div className="stats comparison-metrics">
                                    {ratioStat}
                                    <Stat
                                        label={t("matched_days")}
                                        value={data.matched_days}
                                    />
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
                            )}
                            {data.matched_days === 0 && (
                                <Notice>
                                    {t(
                                        data.forecast_time == null &&
                                            !data.days.some(
                                                (day) =>
                                                    day.issue ||
                                                    day.predicted_energy_mwh !=
                                                        null ||
                                                    day.hours.some(
                                                        (hour) =>
                                                            hour.predicted_energy_mwh !=
                                                            null,
                                                    ) ||
                                                    day.reason ===
                                                        "invalid_forecast_data",
                                            )
                                            ? "no_forecast_to_compare"
                                            : "no_complete_production_and_reference_pairs_are",
                                    )}
                                </Notice>
                            )}
                            {missingReasons.size > 0 && (
                                <details
                                    open={
                                        data.matched_days === 0 &&
                                        data.requested_days <= 31
                                    }
                                >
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
                            {!single && (
                                <DailyComparison
                                    key={`${data.start_date}/${data.end_date}/${data.forecast_time ?? ""}`}
                                    data={data}
                                    caption={dates ?? ""}
                                />
                            )}
                            <HourlyComparison
                                days={hourlyDays}
                                timezone={data.timezone}
                                selected={selectedDay}
                                open={
                                    !!single ||
                                    selectedDay !== undefined ||
                                    !hasDailyValues
                                }
                                error={data.hourly_mae_mwh}
                                matchedHours={data.matched_hours}
                                onChoose={onChooseDay}
                            />
                        </History>
                    </>
                )}
            </Resource>
        </>
    );
}

function ForecastErrorRate({ ratio }: { ratio: number | null }) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const descriptionId = useId();
    const [expanded, setExpanded] = useState(false);
    return (
        <div className="stat comparison-error-rate">
            <span>{t("forecast_error_rate")}</span>
            <strong>{energyDifferencePercent(ratio, format.percent)}</strong>
            <button
                type="button"
                className="comparison-error-rate-help"
                aria-label={t("forecast_error_rate_help")}
                aria-describedby={expanded ? descriptionId : undefined}
                popoverTarget={descriptionId}
            >
                <span aria-hidden="true">i</span>
            </button>
            <p
                className="fine comparison-error-rate-description"
                id={descriptionId}
                popover="auto"
                onToggle={(event) => setExpanded(event.newState === "open")}
            >
                {t(
                    ratio === null
                        ? "forecast_error_rate_zero"
                        : "forecast_error_rate_formula",
                )}
            </p>
        </div>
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
