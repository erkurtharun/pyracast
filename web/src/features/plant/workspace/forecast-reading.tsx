"use client";
import { useTranslations } from "next-intl";
import type { Forecast, PlantScope } from "@/lib/api";
import { useApiQuery, type Loaded } from "@/lib/api/query";
import { ForecastPanel } from "@/features/forecast/forecast-panel";
import { Resource } from "@/ui/resource";

export type ForecastQuery = {
    scope: PlantScope;
    date: string;
    resolution: 30 | 60;
    chosenTime?: { id: number; discardAutomatic: () => void };
    best?: boolean;
    poll: number | false;
};

export function useForecastRead(
    { scope, date, resolution, chosenTime, best, poll }: ForecastQuery,
    enabled = true,
): Loaded<Forecast> {
    const onInvalidRequest =
        chosenTime &&
        ((fields: readonly string[]) => {
            if (fields.includes("forecast_id")) chosenTime.discardAutomatic();
        });
    return useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/",
        {
            path: scope,
            query: {
                date,
                resolution_minutes: resolution,
                forecast_id: chosenTime?.id,
                selection_mode: best ? "best" : undefined,
            },
        },
        { poll, enabled, onInvalidRequest },
    );
}

export function PlantForecast(query: ForecastQuery) {
    const t = useTranslations("PlantWorkspace");
    const resource = useForecastRead(query);
    return (
        <section className="panel">
            <Resource resource={resource} loading={t("loadingGeneration")}>
                {(forecast) => <ForecastPanel forecast={forecast} />}
            </Resource>
        </section>
    );
}
