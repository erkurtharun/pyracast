import { expect, test } from "./support/test";
import type { Locator, Page } from "@playwright/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    answer,
    missingPerformanceDay,
    mockApi,
    type Mock,
} from "./support/workspace";
import type { components } from "../src/lib/schema";
import { errorBody } from "./support/errors";
import {
    forecastIssue,
    hourlyComparison,
    methodComparison,
    mockHourlyComparison,
    plantPath,
    publishedForecast,
} from "./support/forecast-series";

type PerformanceDay = Mock<components["schemas"]["PerformanceDay"]>;

const day = (index: number) =>
    `2026-${index < 20 ? "10" : "11"}-${String(index < 20 ? index + 12 : index - 19).padStart(2, "0")}`;
const shownDay = (index: number) =>
    `${index < 20 ? index + 12 : index - 19} ${index < 20 ? "Oct" : "Nov"} 2026`;

async function openComparison(
    page: Page,
    names = { production: "Production", comparison: "Comparison" },
) {
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page
        .getByRole("button", { name: names.production, exact: true })
        .click();
    await page
        .getByRole("button", { name: names.comparison, exact: true })
        .click();
    return page.locator("section").filter({
        has: page.getByRole("heading", {
            name: names.comparison,
            exact: true,
        }),
    });
}

test("comparison keeps the published forecast beside actual production", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({ json: methodComparison() }),
    );
    const comparison = await openComparison(page);
    await expect(comparison.getByRole("table").locator("tbody tr")).toHaveCount(
        2,
    );
    const row = comparison.getByRole("row", { name: /^11 Nov 2026/ });
    await expect(row.getByRole("cell")).toHaveText([
        /11 Nov 2026.*10 Nov 2026, 09:00/s,
        "10.00",
        "12.00",
        "+2.00",
    ]);
    const table = comparison.getByRole("table");
    await expect(table.getByRole("columnheader")).toHaveText([
        "Date",
        "Actual (MWh)",
        "Forecast (MWh)",
        "Forecast − actual (MWh)",
    ]);
    const scroll = table.locator("..");
    const visible = await scroll.boundingBox();
    for (const name of ["Forecast (MWh)", "Forecast − actual (MWh)"]) {
        const header = await table
            .getByRole("columnheader", { name, exact: true })
            .boundingBox();
        expect(header!.x + header!.width).toBeLessThanOrEqual(
            visible!.x + visible!.width,
        );
    }
    expect(await scroll.evaluate((element) => element.scrollLeft)).toBe(0);
    await expect(
        comparison.getByText("Closest to actual of recent forecasts", {
            exact: true,
        }),
    ).toBeVisible();
});

test("available forecast days appear without empty grid rows", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-11T12:00:00Z"));
    await page.setViewportSize({ width: 320, height: 844 });
    await mockApi(page);
    let query = "";
    await page.route("**/plants/21/performance/**", async (route) => {
        query = new URL(route.request().url()).search;
        await route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: "2026-10-12",
                end_date: "2026-11-10",
                matched_days: 8,
                matched_hours: 0,
                hourly_mae_mwh: null,
                requested_days: 30,
                relative_error: 0.2,
                daily_mae_mwh: 2,
                daily_bias_mwh: 2,
                days: Array.from(
                    { length: 30 },
                    (_, index): PerformanceDay => ({
                        date: day(index),
                        status: index < 22 ? "missing" : "matched",
                        reason:
                            index === 0
                                ? "invalid_forecast_data"
                                : index < 22
                                  ? "forecast_not_available"
                                  : null,
                        measured_energy_mwh: index < 22 ? null : 10,
                        predicted_energy_mwh: index < 22 ? null : 12,
                        error_mwh: index < 22 ? null : 2,
                        hours: [],
                        provisional_production: index >= 22,
                    }),
                ),
            }),
        });
    });
    const comparison = await openComparison(page);
    await expect(comparison.getByRole("row")).toHaveCount(9);
    expect(query).toBe("");
    await comparison.getByRole("button", { name: "Show", exact: true }).click();
    await expect
        .poll(() => query)
        .toBe("?start_date=2026-10-12&end_date=2026-11-10");
    await expect(comparison.getByText("Advanced", { exact: true })).toHaveCount(
        0,
    );
    await expect(comparison.getByRole("row")).toHaveCount(9);
    await expect(
        comparison
            .locator(".stat")
            .filter({ hasText: "Absolute error as % of production" }),
    ).toContainText("20%");
    await expect(comparison.locator(".stat")).toHaveCount(4);
    await expect(comparison.getByText(/Days not compared/)).toHaveText([
        "Days not compared (22)",
    ]);
    await expect(
        comparison.locator(".stat").filter({
            hasText: "Average daily difference",
        }),
    ).toHaveText("Average daily difference+2.00 MWhForecast too high");
    await expect(
        comparison.getByLabel("Start date"),
    ).toHaveAccessibleDescription("Up to 90 days.");
    for (const name of ["Forecast (MWh)", "Forecast − actual (MWh)"])
        await expect(
            comparison.getByRole("columnheader", { name, exact: true }),
        ).toBeVisible();
    await expect(
        comparison.getByRole("table", {
            name: "12 Oct 2026 – 10 Nov 2026",
        }),
    ).toBeVisible();
    await expect(
        comparison.getByRole("cell").filter({ hasText: /2026.*Provisional/s }),
    ).toHaveCount(8);
    await expect(
        comparison.getByText("Includes provisional production values.", {
            exact: true,
        }),
    ).toBeVisible();
    await comparison
        .getByText("Days not compared (22)", { exact: true })
        .click();
    await expect(comparison.getByRole("listitem")).toHaveText([
        `The data to compare with cannot be used: ${shownDay(0)}`,
        `No forecast to compare for this day: ${Array.from(
            { length: 21 },
            (_, index) => shownDay(index + 1),
        ).join(", ")}`,
    ]);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(320);
    const scan = await accessibilityViolations(page);
    expect(scan).toEqual([]);
    await comparison.getByLabel("Start date").fill("2026-10-22");
    await comparison.getByRole("button", { name: "Show", exact: true }).click();
    await expect
        .poll(() => new URLSearchParams(query).get("start_date"))
        .toBe("2026-10-22");
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(320);
});

test("the two dates and the button sit on one line with the range's limit under them", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await mockApi(page);
    const comparison = await openComparison(page);
    const start = comparison.getByLabel("Start date");
    const end = comparison.getByLabel("End date");
    const limit = comparison.getByText("Up to 90 days.", { exact: true });
    await expect(start).toHaveAccessibleDescription("Up to 90 days.");
    await expect(end).toHaveAccessibleDescription("Up to 90 days.");
    await expect(limit).toHaveCount(1);

    const box = async (element: Locator) => (await element.boundingBox())!;
    const bottom = async (element: Locator) => {
        const { y, height } = await box(element);
        return y + height;
    };
    const show = comparison.getByRole("button", { name: "Show", exact: true });
    const line = await bottom(start);
    expect(await bottom(end)).toBeCloseTo(line, 0);
    expect(await bottom(show)).toBeCloseTo(line, 0);
    expect((await box(limit)).y).toBeGreaterThanOrEqual(line);
});

test("a completely unavailable comparison stays compact", async ({ page }) => {
    await mockApi(page);
    await page.route("**/plants/21/performance/**", async (route) => {
        await route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: "2026-10-12",
                end_date: "2026-11-10",
                matched_days: 0,
                matched_hours: 0,
                hourly_mae_mwh: null,
                requested_days: 30,
                relative_error: null,
                daily_mae_mwh: null,
                daily_bias_mwh: null,
                days: Array.from(
                    { length: 30 },
                    (_, index): PerformanceDay => ({
                        date: day(index),
                        status: "missing",
                        reason: "forecast_not_available",
                        measured_energy_mwh: null,
                        predicted_energy_mwh: null,
                        error_mwh: null,
                        hours: [],
                    }),
                ),
            }),
        });
    });
    const comparison = await openComparison(page);
    await expect(
        comparison.getByText("No forecast to compare for these dates.", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(comparison.getByRole("table")).toHaveCount(0);
    await expect(comparison.locator(".stat")).toHaveCount(0);
    const notice = comparison.getByText(
        "No forecast to compare for these dates.",
        { exact: true },
    );
    const reasons = comparison.getByRole("listitem").first();
    const download = comparison.getByRole("button", {
        name: "Download daily CSV",
    });
    expect((await notice.boundingBox())!.y).toBeLessThan(
        (await download.boundingBox())!.y,
    );
    expect((await reasons.boundingBox())!.y).toBeLessThan(
        (await download.boundingBox())!.y,
    );
    await expect(comparison.getByRole("listitem")).toHaveText([
        `No forecast to compare for this day: ${Array.from(
            { length: 30 },
            (_, index) => shownDay(index),
        ).join(", ")}`,
    ]);
});

test("the forecast time select aligns with the date fields on desktop and fills its row on a phone", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: { ...methodComparison(), forecast_times: ["09:50", "08:50"] },
        }),
    );
    await page.route("**/plants/21/forecast/**", (route) => {
        const forecast = publishedForecast(60);
        const options = forecast.selection!.options!;
        return route.fulfill({
            json: {
                ...forecast,
                selection: {
                    ...forecast.selection,
                    options: [...options, { ...options[0], forecast_id: 2 }],
                },
            },
        });
    });
    for (const [path, dateLabel, timeField] of [
        ["production/?view=comparison", "Start date", ".comparison-time"],
        [
            "forecast/?date=2026-11-11",
            "Forecast date",
            ".plant-forecast-controls",
        ],
    ] as const) {
        await page.setViewportSize({ width: 1280, height: 900 });
        await page.goto(`${plantPath}/${path}`);
        const date = page.getByLabel(dateLabel, { exact: true });
        const select = page.getByLabel("Forecast time", { exact: true });
        await expect(select).toBeVisible();
        expect
            .soft((await select.boundingBox())!.width)
            .toBeCloseTo((await date.boundingBox())!.width, 0);
        await page.setViewportSize({ width: 390, height: 844 });
        const row = await page.locator(timeField).boundingBox();
        expect((await select.boundingBox())!.width).toBeCloseTo(row!.width, 0);
    }
});

test("a failed refresh on return keeps the comparison until a retry loads it", async ({
    page,
}) => {
    const hours = hourlyComparison().days.find(
        ({ date }) => date === "2026-11-10",
    )!.hours;
    await page.clock.install({ time: new Date("2026-11-11T12:00:00Z") });
    await mockApi(page);
    let unavailable = false;
    await page.route("**/plants/21/performance/**", (route) =>
        unavailable
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", "Comparison service is busy."),
              })
            : route.fulfill({
                  json: answer("PerformanceOutput", {
                      start_date: "2026-11-09",
                      end_date: "2026-11-10",
                      matched_days: 1,
                      matched_hours: 3,
                      hourly_mae_mwh: 3.5,
                      requested_days: 2,
                      daily_mae_mwh: 2,
                      daily_bias_mwh: 2,
                      days: [
                          {
                              date: "2026-11-09",
                              status: "missing",
                              reason: "forecast_not_available",
                              measured_energy_mwh: null,
                              predicted_energy_mwh: null,
                              error_mwh: null,
                              hours: [],
                          },
                          {
                              date: "2026-11-10",
                              status: "matched",
                              reason: null,
                              measured_energy_mwh: 10,
                              predicted_energy_mwh: 12,
                              error_mwh: 2,
                              hours,
                          },
                      ],
                  }),
              }),
    );
    await openComparison(page);
    const missing = page.getByText("Days not compared (1)", { exact: true });
    const counts = page.getByText(/Days not compared/);
    const hourly = page.getByRole("table", { name: /^10 Nov 2026/ });
    const download = page.getByRole("button", {
        name: "Download hourly CSV",
        exact: true,
    });
    await expect(missing).toBeVisible();
    await expect(counts).toHaveText(["Days not compared (1)"]);
    await expect(hourly.locator("tbody tr")).toHaveCount(3);
    await expect(download).toBeVisible();
    await page.clock.runFor(5_000);
    unavailable = true;
    const failed = page.waitForResponse(
        (response) =>
            response.url().includes("/performance/") &&
            response.status() === 503,
    );
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    await failed;
    const notice = page
        .getByRole("alert")
        .filter({ hasText: "Could not refresh" });
    await expect(notice).toContainText("Comparison service is busy.");
    await expect(missing).toBeVisible();
    await expect(counts).toHaveText(["Days not compared (1)"]);
    await expect(hourly).toBeVisible();
    await expect(hourly.locator("tbody tr")).toHaveCount(3);
    await expect(download).toBeVisible();
    unavailable = false;
    await notice
        .getByRole("button", { name: "Try again", exact: true })
        .click();
    await expect(notice).toHaveCount(0);
    await expect(missing).toBeVisible();
    await expect(counts).toHaveText(["Days not compared (1)"]);
});

test("a fully compared range hides days not compared and marks only a provisional day", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-11T12:00:00Z"));
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: "2026-11-09",
                end_date: "2026-11-10",
                matched_days: 2,
                matched_hours: 0,
                hourly_mae_mwh: null,
                requested_days: 2,
                relative_error: 0.1,
                daily_mae_mwh: 1,
                daily_bias_mwh: -1,
                days: ["2026-11-09", "2026-11-10"].map(
                    (date, index): PerformanceDay => ({
                        date,
                        status: "matched",
                        reason: null,
                        measured_energy_mwh: 10,
                        predicted_energy_mwh: 9,
                        error_mwh: -1,
                        hours: [],
                        provisional_production: index === 1,
                    }),
                ),
            }),
        }),
    );
    const comparison = await openComparison(page);
    await expect(
        comparison.locator(".stat").filter({
            hasText: "Average daily difference",
        }),
    ).toHaveText("Average daily difference−1.00 MWhForecast too low");
    await expect(comparison.getByText(/^Days not compared\b/)).toHaveCount(0);
    await expect(
        comparison.getByRole("table", {
            name: "9 Nov 2026 – 10 Nov 2026",
        }),
    ).toBeVisible();
    for (const name of [
        "Actual (MWh)",
        "Forecast (MWh)",
        "Forecast − actual (MWh)",
    ])
        await expect(
            comparison.getByRole("columnheader", { name, exact: true }),
        ).toBeVisible();
    await expect(
        comparison.getByRole("cell", { name: "Compared", exact: true }),
    ).toHaveCount(0);
    await expect(
        comparison
            .getByRole("row", { name: /^10 Nov 2026/ })
            .getByRole("cell")
            .first(),
    ).toHaveText(/10 Nov 2026.*Provisional/s);
    await expect(
        comparison.getByRole("img", { name: "Absolute error by day" }),
    ).toBeVisible();
});

test("a range with requested days and none compared counts the days not compared", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: "2026-10-12",
                end_date: "2026-11-10",
                matched_days: 0,
                matched_hours: 0,
                hourly_mae_mwh: null,
                requested_days: 30,
                relative_error: null,
                daily_mae_mwh: null,
                daily_bias_mwh: null,
                days: Array.from({ length: 30 }, (_, index) =>
                    missingPerformanceDay(day(index)),
                ),
            }),
        }),
    );
    const comparison = await openComparison(page);
    await expect(
        comparison.getByText("No forecast to compare for these dates.", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        comparison.getByText("Days not compared (30)", { exact: true }),
    ).toBeVisible();
});

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    const noForecast = tr
        ? "Bu tarihler için karşılaştırılacak tahmin yok."
        : "No forecast to compare for these dates.";
    const noComparison = tr
        ? "Bu tarih aralığında karşılaştırılabilen gün yok."
        : "No day in this date range can be compared.";
    for (const kind of [
        "no forecast",
        "issue without a meter",
        "invalid forecast data",
        "chosen time",
    ] as const) {
        test(`comparison describes a range with ${kind} in ${language}`, async ({
            page,
        }) => {
            const date = "2026-11-09";
            await mockHourlyComparison(page, language, "viewer", () => ({
                ...hourlyComparison(),
                start_date: date,
                end_date: date,
                requested_days: 1,
                matched_days: 0,
                matched_hours: 0,
                hourly_mae_mwh: null,
                daily_mae_mwh: null,
                daily_bias_mwh: null,
                relative_error: null,
                days: [
                    {
                        ...missingPerformanceDay(date),
                        issue:
                            kind === "issue without a meter"
                                ? forecastIssue
                                : null,
                        reason:
                            kind === "chosen time"
                                ? "no_forecast_at_time"
                                : kind === "invalid forecast data"
                                  ? "invalid_forecast_data"
                                  : kind === "issue without a meter"
                                    ? "incomplete_or_invalid_day"
                                    : "forecast_not_available",
                    },
                ],
            }));
            const query = kind === "chosen time" ? "&time=09%3A50" : "";
            await page.goto(
                `${plantPath}/production/?view=comparison&start=${date}&end=${date}${query}`,
            );
            await expect(
                page.getByText(
                    kind === "no forecast" ? noForecast : noComparison,
                    { exact: true },
                ),
            ).toBeVisible();
            if (kind === "chosen time") {
                await expect(
                    page.getByRole("listitem").filter({
                        hasText: tr
                            ? "Seçilen saatte tahmin yok"
                            : "No forecast at the chosen time",
                    }),
                ).toBeVisible();
            }
        });
    }
}
