import { useLocale, useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";

const compactDates = new Map<string, Intl.DateTimeFormat>();

function shortTurkishDate(value: string, timeZone: string, year?: "numeric") {
    const key = `${timeZone}/${year ?? ""}`;
    let formatter = compactDates.get(key);
    if (!formatter) {
        formatter = new Intl.DateTimeFormat("tr", {
            timeZone,
            day: "numeric",
            month: "short",
            year,
        });
        compactDates.set(key, formatter);
    }
    return formatter.format(new Date(value));
}

export function ComparisonDate({
    day,
    timezone,
    compact = false,
    provisional = false,
}: {
    day: Pick<
        components["schemas"]["PerformanceDay"],
        "date" | "issue" | "forecast_slot_at"
    >;
    timezone: string;
    compact?: boolean;
    provisional?: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
    const locale = useLocale();
    const format = useFormat();
    const short = compact && locale === "tr";
    const date = short
        ? shortTurkishDate(day.date, "UTC", "numeric")
        : format.day(day.date);
    const slot = day.forecast_slot_at ?? day.issue?.slot_at;
    const reference =
        slot &&
        (short
            ? `${shortTurkishDate(slot, timezone, format.date(slot, timezone).endsWith(day.date.slice(0, 4)) ? undefined : "numeric")}, ${format.clock(slot, timezone)}`
            : format.time(slot, timezone));
    return (
        <>
            <time dateTime={day.date}>{date}</time>
            {provisional && (
                <div className="fine">{t("provisional_production")}</div>
            )}
            {slot && (
                <div className="fine comparison-reference">
                    <time dateTime={slot}>{reference}</time>
                </div>
            )}
        </>
    );
}
