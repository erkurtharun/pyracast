"use client";
import { useTranslations } from "next-intl";
import type { Forecast } from "@/lib/api";
import { Empty } from "@/ui/ui";

export function ForecastUnavailable({ forecast }: { forecast: Forecast }) {
    const t = useTranslations("Forecast");
    return forecast.unavailable_reason === "configuration_unavailable" ? (
        <Empty title={t("no_configuration_for_this_day")}>
            {t("no_configuration_existed_before_the_selected_day")}
        </Empty>
    ) : (
        <Empty title={t("no_forecast_for_this_day_yet")} />
    );
}
