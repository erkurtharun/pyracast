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

export function PlantForecast({ resource }: { resource?: Loaded<Forecast> }) {
    const t = useTranslations("PlantWorkspace");
    const loading = t("loadingGeneration");
    return (
        <section className="panel">
            {resource ? (
                <Resource resource={resource} loading={loading}>
                    {(forecast) => <ForecastPanel forecast={forecast} />}
                </Resource>
            ) : (
                <p role="status">{loading}</p>
            )}
        </section>
    );
}
