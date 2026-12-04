import { useLocale, useTranslations } from "next-intl";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";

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
    date,
    provisional,
}: {
    date: string;
    provisional: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
    const locale = useLocale();
    const format = useFormat();
    const label =
        locale === "tr"
            ? shortTurkishDate(date, "UTC", "numeric")
            : format.day(date);
    return (
        <>
            <time dateTime={date}>{label}</time>
            {provisional && (
                <div className="fine">{t("provisional_production")}</div>
            )}
        </>
    );
}

export function ComparisonForecastTime({
    slot,
    date,
    timezone,
}: {
    slot: string | null | undefined;
    date: string;
    timezone: string;
}) {
    const interval = useTranslations("ForecastIntervals");
    const locale = useLocale();
    const format = useFormat();
    if (!slot)
        return <td aria-label={interval("data_unavailable")}>{MISSING}</td>;

    let reference;
    if (locale === "tr") {
        const sameYear = format.date(slot, timezone).endsWith(date.slice(0, 4));
        const day = shortTurkishDate(
            slot,
            timezone,
            sameYear ? undefined : "numeric",
        );
        reference = `${day}, ${format.clock(slot, timezone)}`;
    } else {
        reference = format.time(slot, timezone);
    }
    return (
        <td>
            <time dateTime={slot}>{reference}</time>
        </td>
    );
}
