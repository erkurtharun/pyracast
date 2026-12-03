import { expect, test } from "@playwright/test";
import {
    planTemplate,
    readPlanFile,
    type PlanFileError,
} from "../src/features/production/plan-file";

const headers = ["starts_at", "decision_at", "energy_mwh"];
const prices = ["shortfall_cost_per_mwh", "surplus_cost_per_mwh", "currency"];
const start = "2026-10-02T10:00:00+03:00";
const decision = "2026-10-01T11:45:00+03:00";

function csv(delimiter: string, ...rows: string[][]): string {
    return rows.map((row) => row.join(delimiter)).join("\r\n");
}

function read(text: string, zone = "Europe/Istanbul") {
    return readPlanFile(
        text,
        zone,
        (reason: PlanFileError, row) => new Error(`${reason}:${row}`),
    );
}

test("the English and Turkish templates import their sample as the same plan", () => {
    const english = read(planTemplate("en"));
    const turkish = read(planTemplate("tr"));
    expect(english).toEqual([
        {
            target_date: "2026-10-02",
            decision_at: decision,
            source_version: "2026-10-01T08:45:00.000Z",
            hours: [{ starts_at: start, energy_mwh: "2.5" }],
        },
    ]);
    expect(turkish).toEqual(english);
});

test("tab-separated plans keep explicit zero energy and signed optional costs", () => {
    const [plan] = read(
        csv(
            "\t",
            [...headers, ...prices],
            [start, decision, "0", "0", "-12,50", "try"],
        ),
    );
    expect(plan?.hours).toEqual([
        {
            starts_at: start,
            energy_mwh: "0",
            shortfall_cost_per_mwh: "0",
            surplus_cost_per_mwh: "-12.50",
            currency: "TRY",
        },
    ]);
});

test("the delivery date follows plant midnight and a repeated clock hour keeps both offsets", () => {
    const original = "2026-10-24T10:00:00+02:00";
    const equivalent = "2026-10-24T08:00:00Z";
    const firstDay = [
        "2026-10-24T22:00:00Z",
        "2026-10-25T02:00:00+02:00",
        "2026-10-25T02:00:00+01:00",
    ] as const;
    const nextDay = "2026-10-25T23:00:00Z";
    const plans = read(
        csv(
            ",",
            headers,
            [firstDay[0], original, "0"],
            [firstDay[1], equivalent, "1"],
            [firstDay[2], original, "2"],
            [nextDay, original, "0"],
        ),
        "Europe/Berlin",
    );
    expect(plans.map((plan) => plan.target_date)).toEqual([
        "2026-10-25",
        "2026-10-26",
    ]);
    expect(
        plans.map((plan) => plan.hours.map((hour) => hour.starts_at)),
    ).toEqual([firstDay, [nextDay]]);
});

test("incomplete rate headers, partial rates and invalid values are refused", () => {
    expect(() =>
        read(csv(",", [...headers, "currency"], [start, decision, "0", "TRY"])),
    ).toThrow("header:1");
    for (const rates of [
        ["", "", "TRY"],
        ["7.5", "bad", "TRY"],
        ["7.5", "-2", "TL"],
    ]) {
        expect(() =>
            read(
                csv(
                    ",",
                    [...headers, ...prices],
                    [start, decision, "0", ...rates],
                ),
            ),
        ).toThrow("prices:2");
    }
});

test("a decision revision requires the same source reference on every hourly row", () => {
    expect(() =>
        read(
            csv(
                ",",
                [...headers, "source_version"],
                [start, decision, "0", "v1"],
                ["2026-10-02T11:00:00+03:00", decision, "1", "v2"],
            ),
        ),
    ).toThrow("reference:3");
});

test("a delivery or decision timestamp without a UTC offset is refused", () => {
    for (const row of [
        [start.slice(0, -6), decision, "0"],
        [start, decision.slice(0, -6), "0"],
    ]) {
        expect(() => read(csv(";", headers, row))).toThrow("time:2");
    }
});

test("impossible dates and 24:00 are rejected before making a delivery day", () => {
    for (const row of [
        ["2026-02-30T10:00:00+03:00", decision, "0"],
        ["2026-10-02T24:00:00+03:00", decision, "0"],
        [start, "2026-09-31T11:45:00+03:00", "0"],
        [start, "2026-10-01T24:00:00+03:00", "0"],
    ]) {
        expect(() => read(csv(",", headers, row))).toThrow("time:2");
    }
});

test("equivalent offsets cannot duplicate a delivery hour in a decision revision", () => {
    expect(() =>
        read(
            csv(
                ",",
                headers,
                [start, decision, "0"],
                ["2026-10-02T07:00:00.000000Z", "2026-10-01T08:45:00Z", "1"],
            ),
        ),
    ).toThrow("duplicateHour:3");
});

test("UTC decision keys merge offset representations and preserve six fractional digits", () => {
    const plans = read(
        csv(
            ",",
            headers,
            [start, "2026-10-01T11:45:00.123001+03:00", "0"],
            ["2026-10-02T11:00:00+03:00", "2026-10-01T08:45:00.123001Z", "1"],
            [start, "2026-10-01T08:45:00.123002Z", "2"],
        ),
    );
    expect(plans.map((plan) => plan.source_version)).toEqual([
        "2026-10-01T08:45:00.123001Z",
        "2026-10-01T08:45:00.123002Z",
    ]);
    expect(plans.map((plan) => plan.hours.length)).toEqual([2, 1]);
});

test("a decision cannot follow the plant delivery day start", () => {
    const midnight = "2026-10-01T21:00:00Z";
    expect(read(csv(",", headers, [start, midnight, "0"]))).toHaveLength(1);
    for (const late of [
        "2026-10-01T21:00:00.000001Z",
        "2026-10-01T23:00:00+01:00",
    ]) {
        expect(() => read(csv(",", headers, [start, late, "0"]))).toThrow(
            "decision:2",
        );
    }
});

test("a timezone can start the delivery day with a skipped midnight", () => {
    const dayStart = "2026-09-06T04:00:00Z";
    const delivery = "2026-09-06T02:00:00-03:00";
    const parse = (timestamp: string) =>
        read(csv(",", headers, [delivery, timestamp, "0"]), "America/Santiago");
    expect(parse(dayStart)).toHaveLength(1);
    expect(() => parse("2026-09-06T04:00:00.000001Z")).toThrow("decision:2");
});
