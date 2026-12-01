"use client";
import { useTranslations } from "next-intl";
import { useEffect, useEffectEvent } from "react";
import type { PlantScope } from "@/lib/api";
import { cadence } from "@/lib/api/query";
import type { PlantAddress, PlantView } from "@/lib/routes";
import { DataSourceControl } from "@/features/forecast/data-source";
import {
    clampDate,
    dateBounds,
    type DataSource,
} from "@/features/forecast/date-bounds";
import { ForecastTimeControl } from "@/features/forecast/forecast-time";
import { ViewNav } from "@/ui/action";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { ControlField, Select } from "@/ui/form";
import { Notice } from "@/ui/ui";
import {
    PlantForecast,
    useForecastRead,
    type ForecastQuery,
} from "./forecast-reading";

export type ForecastChoice =
    | { mode: "auto" }
    | { mode: "best" }
    | { mode: "manual"; date: string; forecastId: number };

export type ForecastOptions = {
    resolution: "30" | "60";
    source: DataSource;
    choice: ForecastChoice;
};

export function keptChoice(
    choice: ForecastChoice,
    date: string,
    today: string,
): ForecastChoice {
    const kept =
        choice.mode === "manual"
            ? choice.date === date
            : choice.mode !== "best" || date < today;
    return kept ? choice : { mode: "auto" };
}

export function ForecastSection({
    scope,
    timezone,
    configurationId,
    view,
    date,
    leaving,
    options,
    onOptions,
    show,
}: {
    scope: PlantScope;
    timezone: string;
    configurationId: number | undefined;
    view: PlantView<"forecast">;
    date: string;
    leaving: boolean;
    options: ForecastOptions;
    onOptions: (options: ForecastOptions) => void;
    show: (next: PlantAddress) => void;
}) {
    const t = useTranslations("PlantWorkspace");
    const format = useFormat();
    const { resolution, source, choice } = options;
    const today = plantDay(timezone);
    const bounds = dateBounds(source, today);
    const offersBest =
        source === "forecast" && view === "generation" && date < today;
    const leavingGeneration = leaving && view === "generation";
    const read: ForecastQuery = {
        scope,
        electrical: view === "generation",
        date,
        resolution: resolution === "30" ? 30 : 60,
        source,
        poll: date >= plantDay(timezone, -1) ? cadence.live : false,
    };
    const automatic = useForecastRead(read, false);
    const chosenTime =
        source === "forecast" && choice.mode === "manual"
            ? {
                  id: choice.forecastId,
                  discardAutomatic: () => automatic.discard(),
              }
            : undefined;
    const refused = useForecastRead(
        { ...read, chosenTime },
        false,
    ).invalidFields.includes("forecast_id");
    const selectedTime = refused ? undefined : chosenTime;
    const best = offersBest && choice.mode === "best";
    const query: ForecastQuery = { ...read, chosenTime: selectedTime, best };
    const shown = useForecastRead(query, false).data;
    const forgetChoice =
        read.electrical && refused && shown?.selection === null;
    const chooseAutomatic = useEffectEvent(() =>
        onOptions({ ...options, choice: { mode: "auto" } }),
    );
    useEffect(() => {
        if (forgetChoice) chooseAutomatic();
    }, [forgetChoice]);
    const selection = (shown ?? automatic.data)?.selection;
    const times = source === "forecast" ? (selection?.options ?? []) : [];
    const forecastId = selectedTime?.id;
    return (
        <>
            <ViewNav
                label={t("forecastViews")}
                views={[
                    ["generation", t("generation")],
                    ["irradiance", t("irradiance")],
                ]}
                current={view}
                onSelect={(next) => show({ view: next })}
            />
            <div className="forecast-controls" aria-busy={leaving || undefined}>
                <ControlField label={t("forecastDate")}>
                    <input
                        type="date"
                        value={date}
                        min={bounds.min}
                        max={bounds.max}
                        onChange={(event) => show({ date: event.target.value })}
                    />
                </ControlField>
                <DataSourceControl
                    value={source}
                    onChange={(next) => onOptions({ ...options, source: next })}
                />
                {(times.length > 0 || forecastId !== undefined) && (
                    <ForecastTimeControl
                        timezone={timezone}
                        options={times}
                        offersBest={offersBest}
                        value={forecastId ?? (best ? "best" : "auto")}
                        onChoose={(next) =>
                            onOptions({
                                ...options,
                                choice:
                                    typeof next === "number"
                                        ? {
                                              mode: "manual",
                                              date,
                                              forecastId: next,
                                          }
                                        : { mode: next },
                            })
                        }
                    />
                )}
                {view === "generation" && (
                    <Select
                        label={t("resolution")}
                        value={resolution}
                        disabled={leavingGeneration}
                        onChange={(event) =>
                            onOptions({
                                ...options,
                                resolution:
                                    event.target.value === "30" ? "30" : "60",
                            })
                        }
                    >
                        <option value="30">{t("minutes30")}</option>
                        <option value="60">{t("minutes60")}</option>
                    </Select>
                )}
            </div>
            {clampDate(date, bounds) !== date ? (
                <Notice>
                    {t("selectDateInRange", {
                        min: format.day(bounds.min),
                        max: format.day(bounds.max),
                    })}
                </Notice>
            ) : (
                <PlantForecast
                    key={`${view}-${date}-${resolution}-${source}-${forecastId}-${best}-${configurationId}`}
                    {...query}
                />
            )}
        </>
    );
}
