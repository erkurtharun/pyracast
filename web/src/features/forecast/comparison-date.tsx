import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { useExportPlant } from "@/ui/export-plant";

export function ComparisonDate({
    day,
}: {
    day: Pick<
        components["schemas"]["PerformanceDay"],
        "date" | "issue" | "provisional_production"
    >;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const { timezone } = useExportPlant();
    return (
        <>
            {format.day(day.date)}
            {day.provisional_production && (
                <div className="fine">{t("provisional_production")}</div>
            )}
            {day.issue && (
                <div className="fine">
                    {format.time(day.issue.slot_at, timezone)}
                </div>
            )}
        </>
    );
}
