"use client";
import { useTranslations } from "next-intl";
import type { Forecast } from "@/lib/api";
import { forecastExport } from "@/lib/exports";
import { contactEmail } from "@/lib/public-metadata";
import { CsvDownload } from "@/ui/csv-download";
import { useExportPlant } from "@/ui/export-plant";
import { Notice, Tag } from "@/ui/ui";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import { useFormat } from "@/lib/format/use-format";
import {
    dayEnergy,
    forecastFetchedAt,
    hasFlag,
    shownForecastTime,
    type ForecastResult,
    type OutageScenario,
    type ProductionDiagnostic,
} from "./model";

export function ForecastSummary({
    forecast,
    result,
    scenario,
    diagnostic,
    affectedRows,
    rows,
}: {
    forecast: Forecast;
    result: ForecastResult;
    scenario: OutageScenario | null;
    diagnostic: ProductionDiagnostic | null | undefined;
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
    const latestShortfall = diagnostic?.latest_day_status === "shortfall";
    const collected = forecastFetchedAt(forecast, result);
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
            <div className="section-heading">
                <div>
                    <h2>{t("electrical_generation")}</h2>
                    <p className="fine">
                        {forecast.date && format.day(forecast.date)}
                    </p>
                    {forecast.freshness === "stale" && (
                        <p className="fine">
                            {forecast.stale_reason === "connection_inactive"
                                ? t("stale_reason.connection_inactive", {
                                      contact: contactEmail,
                                  })
                                : t("stale_reason.collection_overdue")}
                        </p>
                    )}
                    {collected && (
                        <div className="button-group">
                            <p className="fine">
                                {t("collected_at", {
                                    time: format.time(
                                        collected,
                                        plant.timezone,
                                    ),
                                })}
                            </p>
                            {tag && <Tag phrase>{tag}</Tag>}
                        </div>
                    )}
                </div>
                <div className="button-group">
                    <CsvDownload
                        label={t("download_csv")}
                        build={() =>
                            forecastExport(plant, forecast, rows, {
                                scenario: Boolean(scenario),
                                fetchedAt: shownForecastTime(forecast),
                                file: t("generation_file"),
                                tag,
                            })
                        }
                    />
                </div>
            </div>
            {diagnostic?.evidence_state === "stale" ? null : diagnostic &&
              (latestShortfall || diagnostic.status === "suspected") ? (
                <Notice>
                    {latestShortfall &&
                    diagnostic.latest_performance_index !== null &&
                    diagnostic.latest_matched_day
                        ? t("production_below_model", {
                              percent: format.percent(
                                  1 - diagnostic.latest_performance_index,
                              ),
                              date: format.day(diagnostic.latest_matched_day),
                          })
                        : t("earlier_below_model")}
                </Notice>
            ) : null}
            {scenario && (
                <OutageNotice
                    scenario={scenario}
                    affectedRows={affectedRows}
                    canManage={canManage}
                />
            )}
            {hasFlag(result, "historical_configuration_assumed") && (
                <Notice>
                    {t("estimated_using_settings_recorded_after_this_date")}
                </Notice>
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
