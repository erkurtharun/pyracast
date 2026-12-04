import { expect, test } from "./support/test";
import {
    methodComparison,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { answer, missingPerformanceDay, mockApi } from "./support/workspace";
import { accessibilityViolations } from "./support/accessibility";

const comparison = `${plantPath}/production/?view=comparison`;
const date = "2026-11-11";
const day = {
    source: "company" as const,
    decision_at: "2026-11-10T08:45:00Z",
    comparison_cutoff_at: "2026-11-10T08:45:00Z",
    retrieved_at: null,
    forecast_slot_at: "2026-11-10T07:00:00Z",
    forecast_issued_at: "2026-11-10T07:06:00Z",
    planned_hours: 3,
    matched_hours: 2,
    matched_actual_energy_mwh: 12,
    matched_planned_energy_mwh: 15,
    matched_forecast_energy_mwh: 13,
    hours: [
        {
            planned_energy_mwh: 13,
            forecast_energy_mwh: 11,
            actual_energy_mwh: 10,
        },
        { planned_energy_mwh: 2, forecast_energy_mwh: 2, actual_energy_mwh: 2 },
        {
            planned_energy_mwh: 0,
            forecast_energy_mwh: null,
            actual_energy_mwh: null,
        },
    ].map((row, index) => ({
        ...row,
        start: `${date}T0${index + 5}:00:00Z`,
        end: `${date}T0${index + 6}:00:00Z`,
        provisional_production: index === 0,
    })),
};
const money = {
    status: "available",
    reason: null,
    savings: "30.00",
    currency: "TRY",
    matched_hours: 2,
    priced_hours: 2,
} as const;
const summary = {
    mode: "live",
    source: "company",
    availability: "available",
    live_forecast_days: 1,
    historical_forecast_days: 1,
    planned_hours: 3,
    matched_hours: 2,
    provisional_hours: 1,
    plan_absolute_error_mwh: 3,
    forecast_absolute_error_mwh: 1,
    absolute_error_reduction_mwh: 2,
    financial_scenario: money,
} as const;

test("First KGÜP keeps its source, comparison cutoff and export when a CSV plan also exists", async ({
    page,
}) => {
    await page.setViewportSize({ width: 360, height: 800 });
    await mockHourlyComparison(page, "tr", "viewer");
    await page.route("**/plants/21/performance/**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        const official = query.get("plan_source") !== "company";
        const source = official ? "epias_first_kgup" : "company";
        return route.fulfill({
            json: answer("PerformanceOutput", {
                ...methodComparison(),
                days: [
                    {
                        ...missingPerformanceDay(date),
                        plan_comparison: official
                            ? {
                                  ...day,
                                  source,
                                  decision_at: null,
                                  comparison_cutoff_at: "2026-11-10T09:00:00Z",
                                  retrieved_at: "2026-11-12T03:25:00Z",
                              }
                            : day,
                    },
                ],
                plan_comparison: { ...summary, source },
            }),
        });
    });
    await page.goto(comparison);
    const source = page.getByRole("combobox", { name: "Plan kaynağı" });
    const report = page.getByRole("article", {
        name: "Santral planıyla karşılaştırma",
    });
    await expect(source).toHaveValue("epias_first_kgup");
    await expect(report.getByText("İlk KGÜP mutlak sapması")).toBeVisible();
    await expect(report.getByText(/tahmini dengesizlik maliyeti/)).toHaveCount(
        0,
    );
    await report.getByText("Günlük ve saatlik değerler").click();
    await expect(
        report.getByRole("columnheader", { name: "İlk KGÜP" }),
    ).toBeVisible();
    await expect(
        report.getByText(
            /Karşılaştırma kesiti.*12:00.*EPİAŞ’tan alınma.*06:25/,
        ),
    ).toBeVisible();
    await expect(report.getByText(/Plan bildirimi/)).toHaveCount(0);
    expect(await accessibilityViolations(page)).toEqual([]);

    await source.selectOption("company");
    await expect(page).toHaveURL(/plan_source=company/);
    await expect(source).toHaveValue("company");
    await expect(
        report.getByText("Santral planı mutlak sapması"),
    ).toBeVisible();
    await expect(
        report.getByText(/tahmini dengesizlik maliyeti/),
    ).toBeVisible();
    await source.selectOption("epias_first_kgup");
    await expect(page).toHaveURL(/plan_source=epias_first_kgup/);
    await expect(report.getByText("İlk KGÜP mutlak sapması")).toBeVisible();

    await page.route("**/performance/export/**", (route) =>
        route.fulfill({
            contentType:
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            body: "workbook",
        }),
    );
    const request = page.waitForRequest("**/performance/export/**");
    await page.getByRole("button", { name: "Excel indir" }).click();
    expect(new URL((await request).url()).searchParams.get("plan_source")).toBe(
        "epias_first_kgup",
    );
});

test("an unverified official metering basis preserves the three hourly values without a score", async ({
    page,
}) => {
    await mockHourlyComparison(page, "tr", "viewer");
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: answer("PerformanceOutput", {
                ...methodComparison(),
                days: [
                    {
                        ...missingPerformanceDay(date),
                        plan_comparison: {
                            ...day,
                            source: "epias_first_kgup",
                            decision_at: null,
                            measurement_basis: null,
                            measurement_basis_matches: false,
                            matched_hours: 0,
                            matched_actual_energy_mwh: null,
                            matched_planned_energy_mwh: null,
                            matched_forecast_energy_mwh: null,
                            hours: day.hours.map((hour, index) =>
                                index === 1
                                    ? {
                                          ...hour,
                                          actual_energy_mwh: 8,
                                          planned_energy_mwh: 12,
                                          forecast_energy_mwh: 9,
                                      }
                                    : hour,
                            ),
                        },
                    },
                ],
                plan_comparison: {
                    ...summary,
                    source: "epias_first_kgup",
                    incompatible_plan_days: 1,
                    matched_hours: 0,
                    absolute_error_reduction_mwh: null,
                },
            }),
        }),
    );
    await page.goto(comparison);
    const report = page.getByRole("article", {
        name: "Santral planıyla karşılaştırma",
    });
    await expect(
        report.getByText(/ortak ölçüm esası doğrulanana kadar/),
    ).toBeVisible();
    await report.getByText("Günlük ve saatlik değerler").click();
    await expect(
        report.getByRole("table").getByRole("columnheader"),
    ).toHaveText(["Saat", "Gerçekleşen", "İlk KGÜP", "Pyracast"]);
    await expect(report.locator("tbody tr").nth(1).locator("td")).toHaveText([
        "8,00",
        "12,00",
        "9,00",
    ]);
    await expect(report.locator("tfoot")).toHaveCount(0);
    await expect(report.getByText("İlk KGÜP mutlak sapması")).toHaveCount(0);
});

test("the official plan distinguishes an unavailable mapping from an empty period", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        const availability = query.has("start_date")
            ? "missing_plan"
            : "missing_mapping";
        return route.fulfill({
            json: answer("PerformanceOutput", {
                ...methodComparison(),
                plan_comparison: {
                    ...summary,
                    source: "epias_first_kgup",
                    availability,
                    planned_hours: 0,
                },
            }),
        });
    });

    await page.goto(comparison);
    await expect(
        page.getByText(
            "First KGÜP is waiting for the plant's EPİAŞ unit mapping.",
        ),
    ).toBeVisible();
    await page
        .getByRole("combobox", { name: "Date range" })
        .selectOption("last_week");
    await expect(
        page.getByText(
            "EPİAŞ First KGÜP records are unavailable for this period.",
        ),
    ).toBeVisible();
});

test("the plant plan compares the same hours and distinguishes a zero plan from missing measurements on mobile", async ({
    page,
}) => {
    await page.setViewportSize({ width: 360, height: 800 });
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: answer("PerformanceOutput", {
                ...methodComparison(),
                days: [
                    {
                        ...missingPerformanceDay(date),
                        plan_comparison: day,
                    },
                ],
                plan_comparison: summary,
            }),
        }),
    );
    await page.goto(comparison);
    const report = page.getByRole("article", { name: "Plant plan comparison" });
    await expect(
        report.getByText("With Pyracast, deviation was 2.00 MWh lower"),
    ).toBeVisible();
    await expect(
        report.getByText(/2 of 3 planned hours compared.*1 provisional hour/),
    ).toBeVisible();
    await expect(
        report.getByText(
            /Estimated imbalance cost with Pyracast was .*30.00 lower/,
        ),
    ).toBeVisible();
    await report.getByText("Daily and hourly values").click();
    const table = report.getByRole("table");
    await expect(table.getByRole("columnheader")).toHaveText([
        "Time",
        "Actual",
        "Plan",
        "Pyracast",
    ]);
    await expect(table.locator("tbody tr").last().locator("td")).toHaveText([
        "—",
        "0.00",
        "—",
    ]);
    await expect(table.locator("tfoot tr").locator("th, td")).toHaveText([
        "Total (2 hours)",
        "12.00",
        "15.00",
        "13.00",
    ]);
    expect(
        await table.evaluate(
            (el) => el.scrollWidth <= el.parentElement!.clientWidth,
        ),
    ).toBe(true);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("a historical simulation can be opened without a live match and its Excel export preserves the calendar month and mode", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-12-01T10:00:00Z"));
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        const historical = query.get("plan_mode") === "historical";
        return route.fulfill({
            json: answer("PerformanceOutput", {
                ...methodComparison(),
                start_date: query.get("start_date") ?? "2026-11-30",
                end_date: query.get("end_date") ?? "2026-11-30",
                days: [
                    {
                        ...missingPerformanceDay(date),
                        plan_comparison: {
                            ...day,
                            forecast_configuration_assumed: historical,
                            forecast_calculated_at: historical
                                ? "2026-11-27T14:25:00Z"
                                : null,
                        },
                    },
                ],
                plan_comparison: {
                    ...summary,
                    mode: historical ? "historical" : "live",
                    live_forecast_days: 0,
                    historical_assumed_days: 1,
                    matched_hours: historical ? 2 : 0,
                    plan_absolute_error_mwh: historical ? 3 : null,
                    forecast_absolute_error_mwh: historical ? 4 : null,
                    absolute_error_reduction_mwh: historical ? -1 : null,
                    financial_scenario: {
                        ...money,
                        status: "unavailable",
                        reason: "missing_costs",
                        priced_hours: 1,
                        savings: null,
                    },
                },
            }),
        });
    });
    await page.goto(comparison);
    const report = page.getByRole("article", { name: "Plant plan comparison" });
    await expect(
        report.getByText(/No hours have both a forecast published/),
    ).toBeVisible();
    await page
        .getByRole("combobox", { name: "Date range" })
        .selectOption("last_calendar_month");
    await expect(page).toHaveURL(/start=2026-11-01&end=2026-11-30/);
    const mode = report.getByRole("combobox", { name: "Pyracast forecast" });
    await mode.focus();
    await mode.press("End");
    await expect(
        report.getByText("With Pyracast, deviation was 1.00 MWh higher"),
    ).toBeVisible();
    await expect(
        report.getByText(/Contract prices cover 1 of 2 hours/),
    ).toBeVisible();
    await expect(page).toHaveURL(/plan_mode=historical/);
    await expect(mode).toBeFocused();
    await report.getByText("Daily and hourly values").click();
    await expect(
        report.getByText(/Simulation reference.*Calculated 27 Nov 2026, 17:25/),
    ).toBeVisible();
    await expect(
        report.getByText("Plant settings for this day were approved later."),
    ).toBeVisible();
    await page.route("**/performance/export/**", (route) =>
        route.fulfill({
            status: 200,
            contentType:
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            body: "workbook",
        }),
    );
    const request = page.waitForRequest("**/performance/export/**");
    await page.getByRole("button", { name: "Download Excel" }).click();
    const query = new URL((await request).url()).searchParams;
    expect(Object.fromEntries(query)).toMatchObject({
        start_date: "2026-11-01",
        end_date: "2026-11-30",
        plan_mode: "historical",
    });
});

test("the Turkish plan report keeps matched coverage and all three energy series readable on phone and desktop", async ({
    page,
}, testInfo) => {
    await mockHourlyComparison(page, "tr", "viewer");
    await page.clock.setFixedTime(new Date("2026-12-03T12:00:00Z"));
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: answer("PerformanceOutput", {
                ...methodComparison(),
                start_date: "2026-11-01",
                end_date: "2026-11-30",
                requested_days: 30,
                days: Array.from({ length: 30 }, (_, index) => {
                    const dateOfMonth = `2026-11-${String(index + 1).padStart(2, "0")}`;
                    return {
                        ...missingPerformanceDay(dateOfMonth),
                        plan_comparison: dateOfMonth === date ? day : null,
                    };
                }),
                plan_comparison: summary,
            }),
        }),
    );
    await page.setViewportSize({ width: 320, height: 760 });
    await page.goto(`${comparison}&start=2026-11-01&end=2026-11-30`);
    const report = page.getByRole("article", {
        name: "Santral planıyla karşılaştırma",
    });
    await expect(
        report.getByText("Pyracast ile sapma 2,00 MWh daha düşük"),
    ).toBeVisible();
    await expect(report.getByText(/30 günün 1 gününde plan var/)).toBeVisible();
    await report.getByText("Günlük ve saatlik değerler").click();
    const panel = page.locator(".panel").filter({ has: report });
    for (const width of [320, 1280]) {
        await page.setViewportSize({
            width,
            height: width === 320 ? 760 : 900,
        });
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
        expect(
            await report
                .getByRole("table")
                .evaluate(
                    (table) =>
                        table.scrollWidth <= table.parentElement!.clientWidth,
                ),
        ).toBe(true);
        await panel.screenshot({
            path: testInfo.outputPath(`plan-tr-${width}.png`),
        });
    }
    expect(await accessibilityViolations(page)).toEqual([]);
});

for (const [savings, expected] of [
    ["-0.00001", /estimated imbalance cost with Pyracast was <.*0\.01 higher/i],
    ["0E-9", /estimated imbalance costs were equal/i],
] as const) {
    test(`a currency result of ${savings} preserves the direction at currency precision`, async ({
        page,
    }) => {
        await mockApi(page);
        await page.route("**/plants/21/performance/**", (route) =>
            route.fulfill({
                json: answer("PerformanceOutput", {
                    ...methodComparison(),
                    days: [
                        {
                            ...missingPerformanceDay(date),
                            plan_comparison: day,
                        },
                    ],
                    plan_comparison: {
                        ...summary,
                        financial_scenario: { ...money, savings },
                    },
                }),
            }),
        );
        await page.goto(comparison);
        const report = page.getByRole("article", {
            name: "Plant plan comparison",
        });
        await expect(report.getByText(expected)).toBeVisible();
        await expect(report.getByText(/Plans for 1 of 2 days/)).toBeVisible();
    });
}

test("a plan with a different meter basis stays inspectable and a period without a plan retains forecast history", async ({
    page,
}) => {
    await mockApi(page);
    const earlier = "2026-11-10";
    await page.route("**/plants/21/performance/**", (route) => {
        const empty =
            new URL(route.request().url()).searchParams.get("start_date") ===
            "2026-10-01";
        return route.fulfill({
            json: answer("PerformanceOutput", {
                ...methodComparison(),
                days: empty
                    ? methodComparison().days
                    : [
                          {
                              ...missingPerformanceDay(earlier),
                              plan_comparison: {
                                  ...day,
                                  measurement_basis_matches: false,
                                  matched_hours: 0,
                                  matched_actual_energy_mwh: null,
                                  matched_forecast_energy_mwh: null,
                                  matched_planned_energy_mwh: null,
                                  hours: [
                                      {
                                          ...day.hours[0],
                                          start: `${earlier}T05:00:00Z`,
                                          end: `${earlier}T06:00:00Z`,
                                          planned_energy_mwh: 7,
                                          actual_energy_mwh: null,
                                          provisional_production: false,
                                          forecast_energy_mwh: 8,
                                      },
                                  ],
                              },
                          },
                          {
                              ...missingPerformanceDay(date),
                              plan_comparison: day,
                          },
                      ],
                plan_comparison: {
                    ...summary,
                    planned_hours: empty ? 0 : 4,
                    incompatible_plan_days: empty ? 0 : 1,
                    financial_scenario: {
                        ...money,
                        status: "unavailable",
                        reason: "mixed_currencies",
                        currency: null,
                        savings: null,
                    },
                },
            }),
        });
    });
    await page.goto(comparison);
    const report = page.getByRole("article", { name: "Plant plan comparison" });
    await expect(
        report.getByText(/1 day excluded because the plan and meter/),
    ).toBeVisible();
    await expect(
        report.getByText(
            "Financial impact unavailable across different currencies.",
        ),
    ).toBeVisible();
    await report.getByText("Daily and hourly values").click();
    await report.getByRole("combobox", { name: "Day" }).selectOption(earlier);
    await expect(report.locator("tbody tr td")).toHaveText([
        "—",
        "7.00",
        "8.00",
    ]);
    await page.goto(`${comparison}&start=2026-10-01&end=2026-10-02`);
    await expect(
        page.getByText("No plant plan has been uploaded for this period."),
    ).toBeVisible();
    await expect(page.getByRole("table").first()).toBeVisible();
    await expect(report).toHaveCount(0);
});
