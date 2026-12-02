"use client";
import { useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useState } from "react";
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

type ForecastResolution = "30" | "60";

export function ForecastSection({
    scope,
    timezone,
    configurationId,
    date,
    resolution,
    onResolution,
    forecast,
    show,
    replaceCurrent,
}: {
    scope: PlantScope;
    timezone: string;
    configurationId: number | undefined;
    date: string;
    resolution: ForecastResolution;
    onResolution: (resolution: ForecastResolution) => void;
    forecast: PlantAddress["forecast"];
    show: (next: PlantAddress) => void;
    replaceCurrent: (next: PlantAddress) => boolean;
}) {
    const t = useTranslations("PlantWorkspace");
    const choice = useTranslations("DataSource");
    const format = useFormat();
    const today = plantDay(timezone);
    const bounds = dateBounds(today);
    const inRange = clampDate(date, bounds) === date;
    const offersBest = date < today;
    const read: ForecastQuery = {
        scope,
        date,
        resolution: resolution === "30" ? 30 : 60,
        poll: date >= plantDay(timezone, -1) ? cadence.live : false,
    };
    const forecastId = typeof forecast === "number" ? forecast : undefined;
    const best = offersBest && forecast === "best";
    const query: ForecastQuery = { ...read, forecastId, best };
    const shown = useForecastRead(query, inRange);
    const refused = shown.invalidFields.some(
        (field) => field === "forecast_id" || field === "selection_mode",
    );
    const recovering =
        forecast !== undefined && !refused && !!shown.error && !shown.data;
    const automatic = useForecastRead(
        { ...read, poll: false },
        inRange && recovering,
    );
    const answer = shown.data ?? automatic.data;
    const options = answer?.selection?.options;
    const forgetChoice =
        forecast !== undefined &&
        (refused ||
            (forecast === "best" && !offersBest) ||
            ((shown.data !== undefined ||
                (recovering && automatic.data !== undefined)) &&
                (options?.length ?? 0) < 2));
    const chooseAutomatic = useEffectEvent(() => {
        if (replaceCurrent({ forecast: undefined }) && refused)
            automatic.discard();
    });
    useEffect(() => {
        if (forgetChoice) chooseAutomatic();
    }, [date, forecast, forgetChoice]);
    const [lastOptions, setLastOptions] = useState({ date, options });
    if (
        answer &&
        (lastOptions.date !== date || lastOptions.options !== options)
    ) {
        setLastOptions({ date, options });
    }
    const times =
        (answer || lastOptions.date !== date ? options : lastOptions.options) ??
        [];
    const choices = [
        ...(offersBest ? [{ value: "best", label: choice("best") }] : []),
        ...times.map((option) => ({
            value: String(option.forecast_id),
            label: format.time(option.slot_at ?? option.fetched_at, timezone),
        })),
    ];
    return (
        <>
            <div className="forecast-controls plant-forecast-controls">
                <ControlField label={t("forecastDate")}>
                    <input
                        type="date"
                        value={date}
                        min={bounds.min}
                        max={bounds.max}
                        onChange={(event) => {
                            const next = event.target.value;
                            show({
                                date: next,
                                forecast:
                                    next && next < today && best
                                        ? "best"
                                        : undefined,
                            });
                        }}
                    />
                </ControlField>
                <Select
                    label={t("resolution")}
                    value={resolution}
                    onChange={(event) =>
                        onResolution(event.target.value === "30" ? "30" : "60")
                    }
                >
                    <option value="30">{t("minutes30")}</option>
                    <option value="60">{t("minutes60")}</option>
                </Select>
                {times.length >= 2 && (
                    <ForecastTimeControl
                        choices={choices}
                        value={
                            forecast === undefined
                                ? undefined
                                : String(forecast)
                        }
                        onChoose={(next) =>
                            show({
                                date,
                                forecast:
                                    next === "best"
                                        ? next
                                        : next
                                          ? Number(next)
                                          : undefined,
                            })
                        }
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
