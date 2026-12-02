"use client";
import { useTranslations } from "next-intl";
import { useEffect, useEffectEvent } from "react";
import type { PlantScope } from "@/lib/api";
import { cadence } from "@/lib/api/query";
import type { PlantAddress } from "@/lib/routes";
import { clampDate, dateBounds } from "@/features/forecast/date-bounds";
import { ForecastTimeControl } from "@/features/forecast/forecast-time";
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
    | { mode: "manual"; date: string; forecastId: number; fetchedAt: string };

type ForecastResolution = "30" | "60";

export type ForecastOptions = {
    resolution: ForecastResolution;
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
    date,
    options,
    onOptions,
    show,
}: {
    scope: PlantScope;
    timezone: string;
    configurationId: number | undefined;
    date: string;
    options: ForecastOptions;
    onOptions: (options: ForecastOptions) => void;
    show: (next: PlantAddress) => void;
}) {
    const t = useTranslations("PlantWorkspace");
    const format = useFormat();
    const { resolution, choice } = options;
    const today = plantDay(timezone);
    const bounds = dateBounds(today);
    const inRange = clampDate(date, bounds) === date;
    const offersBest = date < today;
    const best = offersBest && choice.mode === "best";
    const read: ForecastQuery = {
        scope,
        date,
        resolution: resolution === "30" ? 30 : 60,
        poll: date >= plantDay(timezone, -1) ? cadence.live : false,
    };
    const automatic = useForecastRead(
        read,
        inRange && choice.mode !== "manual" && !best,
    );
    const chosenTime =
        choice.mode === "manual"
            ? {
                  id: choice.forecastId,
                  discardAutomatic: () => automatic.discard(),
              }
            : undefined;
    const alternative = useForecastRead(
        { ...read, chosenTime, best },
        inRange && (chosenTime !== undefined || best),
    );
    const refused = alternative.invalidFields.includes("forecast_id");
    const timeChanged =
        choice.mode === "manual" &&
        alternative.data !== undefined &&
        !alternative.data.selection?.options.some(
            (option) =>
                option.forecast_id === choice.forecastId &&
                option.fetched_at === choice.fetchedAt,
        );
    const forgetChoice = choice.mode === "manual" && (refused || timeChanged);
    const chooseAutomatic = useEffectEvent(() => {
        if (!refused) automatic.discard();
        onOptions({ ...options, choice: { mode: "auto" } });
    });
    useEffect(() => {
        if (forgetChoice) chooseAutomatic();
    }, [forgetChoice]);
    const shown =
        !forgetChoice && (chosenTime || best) ? alternative : automatic;
    const selection = (shown.data ?? automatic.data)?.selection;
    const times = selection?.options ?? [];
    const forecastId = forgetChoice ? undefined : chosenTime?.id;
    return (
        <>
            <div className="forecast-controls plant-forecast-controls">
                <ControlField label={t("forecastDate")}>
                    <input
                        type="date"
                        value={date}
                        min={bounds.min}
                        max={bounds.max}
                        onChange={(event) => show({ date: event.target.value })}
                    />
                </ControlField>
                <Select
                    label={t("resolution")}
                    value={resolution}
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
                {(times.length > 0 || forecastId !== undefined) && (
                    <ForecastTimeControl
                        timezone={timezone}
                        options={times}
                        offersBest={offersBest}
                        value={forecastId ?? (best ? "best" : "auto")}
                        onChoose={(next) => {
                            if (typeof next !== "number") {
                                onOptions({
                                    ...options,
                                    choice: { mode: next },
                                });
                                return;
                            }
                            const option = times.find(
                                (time) => time.forecast_id === next,
                            );
                            if (!option) return;
                            onOptions({
                                ...options,
                                choice: {
                                    mode: "manual",
                                    date,
                                    forecastId: next,
                                    fetchedAt: option.fetched_at,
                                },
                            });
                        }}
                    />
                )}
            </div>
            {!inRange ? (
                <Notice>
                    {t("selectDateInRange", {
                        min: format.day(bounds.min),
                        max: format.day(bounds.max),
                    })}
                </Notice>
            ) : (
                <PlantForecast
                    key={`${date}-${resolution}-${forecastId}-${best}-${configurationId}`}
                    resource={forgetChoice ? undefined : shown}
                />
            )}
        </>
    );
}
