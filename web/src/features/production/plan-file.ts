import Papa from "papaparse";
import { fromPlantInput, plantDay, plantTimestamp } from "@/lib/format/time";
import type { components } from "@/lib/schema";

const columns = {
    starts_at: "Saat başlangıcı",
    decision_at: "Bildirim zamanı",
    energy_mwh: "Plan (MWh)",
    source_version: "Bildirim referansı",
    shortfall_cost_per_mwh: "Eksik üretim birim maliyeti",
    surplus_cost_per_mwh: "Fazla üretim birim maliyeti",
    currency: "Para birimi",
} as const;
type Column = keyof typeof columns;
type Plan = Omit<
    components["schemas"]["ProductionPlanInput"],
    "measurement_basis"
>;
type Hour = Plan["hours"][number];
const required: Column[] = ["starts_at", "decision_at", "energy_mwh"];
const prices: Column[] = [
    "shortfall_cost_per_mwh",
    "surplus_cost_per_mwh",
    "currency",
];
const names = new Map<string, Column>(
    (Object.entries(columns) as [Column, string][]).flatMap(([key, title]) => [
        [key, key],
        [title, key],
    ]),
);
const instant =
    /^(\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))T(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.(\d{1,6}))?)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/;
const decimal = /^-?\d+(?:[.,]\d+)?$/;

function parseInstant(value: string) {
    const match = instant.exec(value);
    const day = match?.[1];
    if (!day || day.startsWith("0000")) return null;
    const midnight = new Date(`${day}T00:00:00Z`);
    if (midnight.toISOString().slice(0, 10) !== day) return null;
    const date = new Date(value);
    if (!Number.isFinite(date.getTime())) return null;
    const iso = date.toISOString();
    if (iso.length !== 24 || iso.startsWith("0000")) return null;
    const submilliseconds = (match?.[2] ?? "").slice(3).replace(/0+$/, "");
    return {
        date,
        submilliseconds,
        key: `${iso.slice(0, -1)}${submilliseconds}Z`,
    };
}

function deliveryDayStart(day: string, zone: string): number {
    const midnight = `${day}T00:00`;
    const first = fromPlantInput(midnight, zone);
    if (first) return Date.parse(first);
    // When the clock skips midnight, use the offset before the gap as the server does.
    const dayBefore = Date.parse(`${midnight}:00Z`) - 86_400_000;
    const offset = plantTimestamp(dayBefore, zone)?.slice(-6) ?? "Z";
    return Date.parse(`${midnight}:00${offset}`);
}

export function planTemplate(locale: string) {
    const tr = locale === "tr";
    const fields = [...required, "source_version" as const, ...prices];
    const header = fields.map((field) => (tr ? columns[field] : field));
    const sample = [
        "2026-10-02T10:00:00+03:00",
        "2026-10-01T11:45:00+03:00",
        tr ? "2,5" : "2.5",
        "",
        "",
        "",
        "",
    ];
    const delimiter = tr ? ";" : ",";
    return `\uFEFF${header.join(delimiter)}\r\n${sample.join(delimiter)}\r\n`;
}

export type PlanFileError =
    | "header"
    | "row"
    | "time"
    | "decision"
    | "duplicateHour"
    | "energy"
    | "prices"
    | "reference";

export function readPlanFile(
    text: string,
    zone: string,
    fail: (reason: PlanFileError, row: number) => Error,
): Plan[] {
    const parsed = Papa.parse<string[]>(text.replace(/^\uFEFF/, ""), {
        skipEmptyLines: "greedy",
        delimitersToGuess: [",", ";", "\t"],
        transform: (value) => value.trim(),
    });
    const [header = [], ...rows] = parsed.data;
    const fields = header.map((name) => names.get(name));
    if (
        !rows.length ||
        fields.includes(undefined) ||
        fields.length !== new Set(fields).size ||
        required.some((field) => !fields.includes(field)) ||
        (prices.some((field) => fields.includes(field)) &&
            !prices.every((field) => fields.includes(field)))
    )
        throw fail("header", 1);
    const error = parsed.errors[0];
    if (error) throw fail("row", (error.row ?? 0) + 1);
    const plans = new Map<string, { plan: Plan; starts: Set<string> }>();
    const dayStarts = new Map<string, number>();
    rows.forEach((cells, index) => {
        const row = index + 2;
        if (cells.length !== fields.length) throw fail("row", row);
        const cell = (field: Column) => cells[fields.indexOf(field)] ?? "";
        const start = cell("starts_at"),
            decision = cell("decision_at");
        const startsAt = parseInstant(start);
        const decidedAt = parseInstant(decision);
        if (!startsAt || !decidedAt) throw fail("time", row);
        const day = plantDay(zone, 0, startsAt.date);
        const dayStart = dayStarts.get(day) ?? deliveryDayStart(day, zone);
        dayStarts.set(day, dayStart);
        const decisionTime = decidedAt.date.getTime();
        if (
            decisionTime > dayStart ||
            (decisionTime === dayStart && decidedAt.submilliseconds)
        )
            throw fail("decision", row);
        const energy = cell("energy_mwh");
        if (!decimal.test(energy) || energy.startsWith("-"))
            throw fail("energy", row);
        const hour: Hour = {
            starts_at: start,
            energy_mwh: energy.replace(",", "."),
        };
        const shortfall = cell("shortfall_cost_per_mwh");
        const surplus = cell("surplus_cost_per_mwh");
        const currency = cell("currency");
        if (shortfall || surplus || currency) {
            if (
                !decimal.test(shortfall) ||
                !decimal.test(surplus) ||
                !/^[A-Za-z]{3}$/.test(currency)
            )
                throw fail("prices", row);
            hour.shortfall_cost_per_mwh = shortfall.replace(",", ".");
            hour.surplus_cost_per_mwh = surplus.replace(",", ".");
            hour.currency = currency.toUpperCase();
        }
        const key = `${day}/${decidedAt.key}`;
        const version = cell("source_version") || decidedAt.key;
        const revision = plans.get(key);
        if (revision) {
            if (revision.starts.has(startsAt.key))
                throw fail("duplicateHour", row);
            if (revision.plan.source_version !== version)
                throw fail("reference", row);
            revision.starts.add(startsAt.key);
            revision.plan.hours.push(hour);
        } else {
            plans.set(key, {
                plan: {
                    target_date: day,
                    decision_at: decision,
                    source_version: version,
                    hours: [hour],
                },
                starts: new Set([startsAt.key]),
            });
        }
    });
    return Array.from(plans.values(), ({ plan }) => plan);
}
