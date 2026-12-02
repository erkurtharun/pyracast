"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import { forecastExport } from "@/lib/exports";
import { CsvDownload } from "@/ui/csv-download";
import { useExportPlant } from "@/ui/export-plant";
import { Notice, Tag } from "@/ui/ui";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import { useFormat } from "@/lib/format/use-format";
import {
    dayEnergy,
    hasFlag,
    shownForecastTime,
    type ForecastResult,
    type OutageScenario,
} from "./model";

export function ForecastHeading({
    date,
    children,
    actions,
}: {
    date: string;
    children?: ReactNode;
    actions?: ReactNode;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    return (
        <div className="section-heading">
            <div>
                <h2>{t("electrical_generation")}</h2>
                <p className="fine">{date && format.day(date)}</p>
                {children}
            </div>
            {actions}
        </div>
    );
}

export function ForecastSummary({
    forecast,
    result,
    scenario,
    affectedRows,
    rows,
}: {
    forecast: Forecast;
    result: ForecastResult;
    scenario: OutageScenario | null;
    affectedRows: Interval[];
    rows: Interval[];
}) {
    const t = useTranslations("Forecast");
    const choice = useTranslations("DataSource");
    const format = useFormat();
    const plant = useExportPlant();
    const canManage = useCanManageWorkspace();
    const daylight = result.daylight;
    const primary = daylight ?? result;
    const affectedDaylight = scenario?.result.daylight;
    const affectedSummary = affectedDaylight ?? scenario?.result;
    const noDaylight = daylight?.status === "polar_night";
    const partial = primary.complete !== true && !noDaylight;
    const affectedPartial =
        affectedSummary?.complete !== true &&
        affectedDaylight?.status !== "polar_night";
    const collected = shownForecastTime(forecast);
    const tag =
        forecast.selection?.rule === "closest_to_production"
            ? choice(
                  forecast.selection.mode === "best"
                      ? "closest_all"
                      : "closest_recent",
              )
            : undefined;
    return (
        <>
            <ForecastHeading
                date={forecast.date}
                actions={
                    <div className="button-group">
                        <CsvDownload
                            label={t("download_csv")}
                            build={() =>
                                forecastExport(plant, forecast, rows, {
                                    scenario: Boolean(scenario),
                                    fetchedAt: collected,
                                    file: t("generation_file"),
                                    tag,
                                })
                            }
                        />
                    </div>
                }
            >
                {forecast.freshness === "stale" && (
                    <p className="fine">
                        {t("stale_reason.collection_overdue")}
                    </p>
                )}
                {collected && (
                    <div className="button-group">
                        <p className="fine">
                            {t("collected_at", {
                                time: format.time(collected, plant.timezone),
                            })}
                        </p>
                        {tag && <Tag phrase>{tag}</Tag>}
                    </div>
                )}
            </ForecastHeading>
            {scenario && (
                <OutageNotice
                    scenario={scenario}
                    affectedRows={affectedRows}
                    canManage={canManage}
                />
            )}
            {noDaylight ? (
                <p className="fine">{t("no_daylight_on_this_date")}</p>
            ) : (
                partial && <Notice>{t("some_forecast_data_is_missing")}</Notice>
            )}
            <div className="stats forecast-stats">
                <DayTotal
                    label={
                        scenario ? t("normal_capacity") : t("estimated_energy")
                    }
                    value={partial ? undefined : dayEnergy(primary)}
                />
                {scenario && (
                    <DayTotal
                        label={t("with_outages_title")}
                        value={
                            affectedPartial
                                ? undefined
                                : dayEnergy(affectedSummary)
                        }
                    />
                )}
            </div>
        </>
    );
}

const CAPACITIES = [
    "available_dc_mw",
    "available_inverter_mw",
    "available_export_mw",
] as const;

function OutageNotice({
    scenario,
    affectedRows,
    canManage,
}: {
    scenario: OutageScenario;
    affectedRows: Interval[];
    canManage: boolean;
}) {
    const t = useTranslations("Forecast");
    const changed =
        hasFlag(scenario.result, "outage_configuration_changed") ||
        affectedRows.some((row) =>
            row.quality_flags?.includes("outage_configuration_changed"),
        );
    if (scenario.status !== "unknown_impact" && !changed) return null;
    const withoutCapacity =
        !changed ||
        scenario.incidents.some((incident) =>
            CAPACITIES.every((field) => incident[field] == null),
        );
    const action = withoutCapacity
        ? canManage && t("enter_capacity_in_the_outage_record")
        : t("update_remaining_capacity_in_outages_after_this");
    return (
        <Notice>
            {[t("outage_impact_is_unknown_for_some_intervals"), action]
                .filter(Boolean)
                .join(" ")}
        </Notice>
    );
}

function DayTotal({
    label,
    value,
}: {
    label: string;
    value: number | null | undefined;
}) {
    const format = useFormat();
    return (
        <div className="stat">
            <span>{label}</span>
            <strong>
                {format.rounded(value, "MWh")}
                {"\u00a0"}
                <small>MWh</small>
            </strong>
        </div>
    );
}
