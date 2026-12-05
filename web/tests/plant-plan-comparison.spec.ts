import type { Page } from "@playwright/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";

const comparison = `${plantPath}/production/?view=comparison`;
const date = "2026-12-03";
const slot = "2026-12-02T06:50:00Z";
const hourlyValues = [
    [0, 0.05, 0.27],
    [0, 2.03, 10.3],
    [6.28, 4.07, 20.3],
    [13.9, 9.6, 29.0],
    [31.18, 13.08, 23.6],
    [38.42, 13.87, 25.3],
    [37.18, 11.76, 20.0],
    [27.89, 7.34, 21.3],
    [11.01, 3.0, 19.1],
    [2.89, 1.62, 10.3],
    [0, 0.06, 0.22],
] as const;
const endpoint = (hour: number) =>
    `${date}T${String(hour).padStart(2, "0")}:00:00+03:00`;
const hours = hourlyValues.map(([actual, forecast], index) => ({
    start: endpoint(index + 7),
    end: endpoint(index + 8),
    measured_energy_mwh: actual,
    predicted_energy_mwh: forecast,
    error_mwh: Number((forecast - actual).toFixed(2)),
    provisional_production: true,
}));
const plan = {
    source: "epias_first_kgup" as const,
    measurement_basis_matches: true,
    forecast_slot_at: slot,
    planned_energy_mwh: 179.69,
    plan_error_mwh: 10.94,
    plan_hourly_mae_mwh: 9.08,
    forecast_hourly_mae_mwh: 9.69,
    matched_hours: 11,
    planned_hours: 11,
    hours: hours.map(
        ({ start, end, measured_energy_mwh, predicted_energy_mwh }, index) => ({
            start,
            end,
            actual_energy_mwh: measured_energy_mwh,
            forecast_energy_mwh: predicted_energy_mwh,
            planned_energy_mwh: hourlyValues[index]![2],
            provisional_production: true,
        }),
    ),
};
const scoredDay = {
    date,
    status: "matched" as const,
    reason: null,
    forecast_slot_at: slot,
    measured_energy_mwh: 168.75,
    predicted_energy_mwh: 66.48,
    error_mwh: -102.27,
    hourly_mae_mwh: 9.69,
    matched_hours: 11,
    provisional_production: "all" as const,
    hours,
    plan_comparison: plan,
};
const dayWithoutForecast = {
    ...scoredDay,
    status: "missing" as const,
    reason: "forecast_not_available" as const,
    forecast_slot_at: null,
    predicted_energy_mwh: null,
    error_mwh: null,
    matched_hours: 0,
    hourly_mae_mwh: null,
    hours: [],
    plan_comparison: {
        ...plan,
        forecast_slot_at: null,
        forecast_hourly_mae_mwh: null,
        plan_hourly_mae_mwh: null,
        matched_hours: 0,
        hours: plan.hours.map((hour) => ({
            ...hour,
            forecast_energy_mwh: null,
        })),
    },
};
const summary = {
    mode: "automatic",
    source: "epias_first_kgup",
    availability: "available",
    compared_hour_days: 14,
    compared_plan_days: 14,
    forecast_closer_days: 11,
    plan_closer_days: 3,
    equal_days: 0,
    matched_hours: 154,
    forecast_hourly_mae_mwh: 5.14,
    plan_hourly_mae_mwh: 7.51,
    forecast_daily_mae_mwh: 34.07,
    plan_daily_mae_mwh: 49.77,
} as const;

async function checkWidths(page: Page) {
    for (const width of [320, 390]) {
        await page.setViewportSize({ width, height: 844 });
        for (const font of ["", "Arial, Liberation Sans, sans-serif"]) {
            const style =
                font &&
                (await page.addStyleTag({
                    content: `* { font-family: ${font} !important; }`,
                }));
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(width);
            for (const region of await page
                .locator(".comparison-results .table-scroll")
                .all()) {
                expect(
                    await region.evaluate(
                        (element) => element.scrollWidth - element.clientWidth,
                    ),
                ).toBe(0);
                await expect(region).not.toHaveAttribute("tabindex", "0");
            }
            if (style)
                await style.evaluate((element) =>
                    element.parentNode?.removeChild(element),
                );
        }
    }
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    test(`the plan's hourly and daily margins are separate in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            requested_days: 1,
            start_date: date,
            end_date: date,
            plan_comparison: summary,
            days: [scoredDay],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.setViewportSize({ width: 320, height: 844 });
        await page.goto(`${comparison}&start=${date}&end=${date}`);
        await expect(
            page.getByText(
                tr
                    ? "Santral planı gerçekleşene ortalamada 0,61 MW daha yakındı."
                    : "The plant plan was 0.61 MW closer to actual on average.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Santral planı gerçekleşene 91,33 MWh daha yakındı."
                    : "The plant plan was 91.33 MWh closer to actual.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr ? "11 saat karşılaştırıldı" : "11 hours compared",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Üretim değerlerinin tümü geçici."
                    : "All production values are provisional.",
                { exact: true },
            ),
        ).toHaveCount(1);
        const table = page.locator(".comparison-hours");
        await expect(table.getByRole("columnheader")).toHaveText(
            tr
                ? ["Saat", "Gerçekleşen", "Pyracast", "Santral planı"]
                : ["Hour", "Actual", "Pyracast", "Plant plan"],
        );
        await expect(table.locator("tr > td:nth-child(3) strong")).toHaveCount(
            7,
        );
        await expect(table.locator("tr > td:nth-child(4) strong")).toHaveCount(
            4,
        );
        await expect(
            table.locator(".comparison-hour-difference .sr-only"),
        ).toHaveCount(22);
        await expect(
            page.getByText(
                /Daily error rate|Günlük hata oranı|Forecast compared with plan|With Pyracast/,
            ),
        ).toHaveCount(0);
        await checkWidths(page);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`range scores use the same complete-day counts in ${language}`, async ({
        page,
    }) => {
        const first = "2026-11-20";
        let hourlyOnly = false;
        await mockHourlyComparison(page, language, "admin", () => ({
            ...hourlyComparison(),
            start_date: first,
            end_date: date,
            requested_days: 14,
            plan_comparison: hourlyOnly
                ? {
                      ...summary,
                      forecast_hourly_mae_mwh: 7.5,
                      compared_plan_days: 0,
                      forecast_closer_days: 0,
                      plan_closer_days: 0,
                      forecast_daily_mae_mwh: null,
                      plan_daily_mae_mwh: null,
                  }
                : summary,
            days: [
                ...Array.from({ length: 13 }, (_, index) => {
                    const day = new Date(Date.UTC(2026, 10, 20 + index))
                        .toISOString()
                        .slice(0, 10);
                    return {
                        ...scoredDay,
                        date: day,
                        hours: [],
                        error_mwh: -10,
                        plan_comparison: {
                            ...plan,
                            hours: [],
                            plan_error_mwh: 51.88,
                            forecast_hourly_mae_mwh: 4,
                            plan_hourly_mae_mwh: 7.71,
                        },
                    };
                }),
                scoredDay,
            ],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${first}&end=${date}`);
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene ortalamada 2,37 MW daha yakındı (%32 daha az hata)."
                    : "Pyracast was 2.37 MW closer to actual on average (32% less error).",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Daha yakın olduğu tam gün: Pyracast 11, santral planı 3"
                    : "Closer on complete days: Pyracast 11 days, plant plan 3 days",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "14 günde 154 saat karşılaştırıldı"
                    : "154 hours on 14 days compared",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene günde ortalama 15,70 MWh daha yakındı."
                    : "Pyracast was 15.70 MWh a day closer to actual on average.",
            ),
        ).toBeVisible();
        await expect(
            page.locator(".comparison-list tbody tr").first().locator("td"),
        ).toHaveText(
            tr
                ? ["Plan 0,61 farkla", "Plan 91,33 farkla"]
                : ["Plan by 0.61", "Plan by 91.33"],
        );
        await expect(
            page.locator(".comparison-list tbody tr").nth(1).locator("td"),
        ).toHaveText(
            tr
                ? ["Pyracast 3,71 farkla", "Pyracast 41,88 farkla"]
                : ["Pyracast by 3.71", "Pyracast by 41.88"],
        );
        await checkWidths(page);
        hourlyOnly = true;
        await page.reload();
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene ortalamada 0,01 MW daha yakındı."
                    : "Pyracast was 0.01 MW closer to actual on average.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByRole("heading", {
                name: tr ? "Ortalama günlük hata" : "Average daily error",
            }),
        ).toHaveCount(0);
        await expect(
            page.getByText(
                tr ? /^Daha yakın olduğu tam gün/ : /^Closer on complete days/,
            ),
        ).toHaveCount(0);
    });

    test(`each measure names its own winner and ties leave no mark in ${language}`, async ({
        page,
    }) => {
        const tiedHour = {
            ...hours[0]!,
            measured_energy_mwh: 0.2,
            predicted_energy_mwh: 0.3,
            error_mwh: 0.1,
        };
        const tiedPlan = {
            ...plan,
            planned_energy_mwh: 0.1,
            plan_error_mwh: -0.1,
            forecast_hourly_mae_mwh: 0.1,
            plan_hourly_mae_mwh: 0.1,
            matched_hours: 1,
            hours: [
                {
                    ...plan.hours[0]!,
                    actual_energy_mwh: 0.2,
                    forecast_energy_mwh: 0.3,
                    planned_energy_mwh: 0.1,
                },
            ],
        };
        let tie = false;
        const previous = "2026-12-02";
        await mockHourlyComparison(page, language, "viewer", (query) => {
            const range = query.get("start_date") === previous;
            const current = tie
                ? {
                      ...scoredDay,
                      measured_energy_mwh: 0.2,
                      predicted_energy_mwh: 0.3,
                      error_mwh: 0.1,
                      matched_hours: 1,
                      hourly_mae_mwh: 0.1,
                      hours: [tiedHour],
                      plan_comparison: tiedPlan,
                  }
                : { ...scoredDay, predicted_energy_mwh: 167.75, error_mwh: -1 };
            return {
                ...hourlyComparison(),
                start_date: range ? previous : date,
                end_date: date,
                requested_days: range ? 2 : 1,
                plan_comparison: summary,
                days: range
                    ? [
                          {
                              ...scoredDay,
                              date: previous,
                              hours: [],
                              plan_comparison: null,
                          },
                          current,
                      ]
                    : [current],
            };
        });
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${date}&end=${date}`);
        await expect(
            page.getByText(
                tr
                    ? "Santral planı gerçekleşene ortalamada 0,61 MW daha yakındı."
                    : "The plant plan was 0.61 MW closer to actual on average.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene 9,94 MWh daha yakındı."
                    : "Pyracast was 9.94 MWh closer to actual.",
            ),
        ).toBeVisible();
        tie = true;
        await page.reload();
        await expect(
            page.getByText(
                tr
                    ? "İkisi de aynı yakınlıktaydı."
                    : "Both were equally close.",
                { exact: true },
            ),
        ).toHaveCount(2);
        await expect(page.locator(".comparison-results strong")).toHaveCount(0);
        await page.goto(`${comparison}&start=${previous}&end=${date}`);
        await expect(
            page.locator(".comparison-list tbody tr").first().locator("td"),
        ).toHaveText(tr ? ["Eşit", "Eşit"] : ["Equal", "Equal"]);
    });

    test(`a complete plan has hourly values even without a forecast in ${language}`, async ({
        page,
    }) => {
        const first = "2026-12-02";
        const planOnly = {
            ...dayWithoutForecast,
            date: first,
            reason: "incomplete_or_invalid_day" as const,
            measured_energy_mwh: null,
            provisional_production: "none" as const,
            plan_comparison: {
                ...dayWithoutForecast.plan_comparison,
                planned_energy_mwh: null,
                plan_error_mwh: null,
                planned_hours: 1,
                hours: [
                    {
                        ...dayWithoutForecast.plan_comparison.hours[0]!,
                        start: `${first}T12:00:00+03:00`,
                        end: `${first}T13:00:00+03:00`,
                        actual_energy_mwh: null,
                        provisional_production: false,
                    },
                ],
            },
        };
        await mockHourlyComparison(page, language, "viewer", (query) => ({
            ...hourlyComparison(),
            start_date: query.get("start_date") ?? date,
            end_date: date,
            plan_comparison: {
                ...summary,
                compared_hour_days: 0,
                compared_plan_days: 0,
            },
            days:
                query.get("start_date") === first
                    ? [planOnly, dayWithoutForecast]
                    : [dayWithoutForecast],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(comparison);
        const opened = page.locator(".comparison-day");
        await expect(
            page.getByText(
                tr ? "Karşılaştırılacak tahmin yok" : "No forecast to compare",
                { exact: true },
            ),
        ).toHaveCount(1);
        await expect(
            opened.getByRole("heading", {
                name: tr ? "Ortalama saatlik hata" : "Average hourly error",
            }),
        ).toHaveCount(0);
        const hourly = opened.locator(".comparison-hours");
        await expect(hourly.getByRole("columnheader").last()).toHaveText(
            tr ? "Santral planı" : "Plant plan",
        );
        await expect(
            hourly.locator("tbody tr").first().locator("td").nth(1),
        ).toContainText("—");
        await expect(
            hourly.locator("tbody tr").first().locator("td").last(),
        ).toContainText(tr ? "0,27" : "0.27");
        await expect(
            hourly
                .locator("tbody tr")
                .first()
                .locator(".comparison-hour-difference"),
        ).toHaveText(tr ? "Gerçekleşenden fark +0,27" : "From actual +0.27");
        await page.goto(`${comparison}&start=${first}&end=${date}`);
        await page
            .locator(".comparison-list tbody tr")
            .last()
            .getByRole("button")
            .click();
        await expect(hourly.locator("tbody tr")).toHaveCount(1);
        await expect(hourly.locator("tbody td").last()).toHaveText(
            tr ? "0,27" : "0.27",
        );
    });

    test(`the opened day leaves a shared reason in the range notice in ${language}`, async ({
        page,
    }) => {
        const first = "2026-12-02";
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: first,
            end_date: date,
            requested_days: 2,
            plan_comparison: {
                ...summary,
                compared_hour_days: 0,
                compared_plan_days: 0,
            },
            days: [{ ...dayWithoutForecast, date: first }, dayWithoutForecast],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${first}&end=${date}`);
        const reason = tr
            ? "Karşılaştırılacak tahmin yok"
            : "No forecast to compare";
        await expect(page.locator(".comparison-results > .notice")).toHaveText(
            reason,
        );
        await expect(page.locator(".comparison-day")).not.toContainText(reason);
    });

    test(`a partly planned range shows the plan only on its own days in ${language}`, async ({
        page,
    }) => {
        const dates = ["2026-11-30", "2026-12-01", "2026-12-02", date];
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: dates[0]!,
            end_date: date,
            requested_days: 4,
            plan_comparison: {
                ...summary,
                compared_hour_days: 2,
                compared_plan_days: 2,
            },
            days: dates.map((day, index) => ({
                ...scoredDay,
                date: day,
                hours: hours.map((hour) => ({
                    ...hour,
                    start: hour.start.replace(date, day),
                    end: hour.end.replace(date, day),
                })),
                plan_comparison:
                    index % 2
                        ? {
                              ...plan,
                              hours: plan.hours.map((hour) => ({
                                  ...hour,
                                  start: hour.start.replace(date, day),
                                  end: hour.end.replace(date, day),
                              })),
                          }
                        : null,
            })),
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${dates[0]}&end=${date}`);
        const hourly = page.locator(".comparison-hours");
        await expect(hourly.getByRole("columnheader")).toHaveCount(4);
        await page
            .locator(".comparison-list tbody tr")
            .nth(1)
            .getByRole("button")
            .click();
        await expect(hourly.getByRole("columnheader")).toHaveCount(3);
        await expect(
            hourly.locator("tbody tr").first().locator("td").first(),
        ).toHaveText(tr ? "0,00" : "0.00");
        await expect(
            hourly
                .locator("tbody tr")
                .first()
                .locator(".comparison-hour-difference"),
        ).toHaveText(tr ? "Gerçekleşenden fark +0,05" : "From actual +0.05");
    });

    test(`whole-day pairs have their own range score in ${language}`, async ({
        page,
    }) => {
        const first = "2026-12-02";
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: first,
            end_date: date,
            requested_days: 2,
            plan_comparison: {
                ...summary,
                compared_hour_days: 0,
                compared_plan_days: 1,
                matched_hours: 0,
                forecast_hourly_mae_mwh: null,
                plan_hourly_mae_mwh: null,
            },
            days: [
                { ...scoredDay, date: first, hours: [], plan_comparison: null },
                {
                    ...scoredDay,
                    hours: [],
                    matched_hours: 0,
                    hourly_mae_mwh: null,
                    plan_comparison: {
                        ...plan,
                        hours: [],
                        matched_hours: 0,
                        forecast_hourly_mae_mwh: null,
                        plan_hourly_mae_mwh: null,
                    },
                },
            ],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${first}&end=${date}`);
        const scores = page.locator(
            ".comparison-results > .comparison-score-grid",
        );
        await expect(scores.getByRole("heading")).toHaveText([
            tr ? "Ortalama günlük hata" : "Average daily error",
        ]);
        await expect(scores.locator("dd")).toHaveText(
            tr
                ? ["34,07 MWh daha yakın", "49,77 MWh"]
                : ["34.07 MWh closer", "49.77 MWh"],
        );
    });

    test(`half a percent less hourly error displays as one percent in ${language}`, async ({
        page,
    }) => {
        const first = "2026-12-02";
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: first,
            end_date: date,
            requested_days: 2,
            plan_comparison: {
                ...summary,
                forecast_hourly_mae_mwh: 57.71,
                plan_hourly_mae_mwh: 58,
            },
            days: [
                { ...scoredDay, date: first, hours: [], plan_comparison: null },
                scoredDay,
            ],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${first}&end=${date}`);
        await expect(
            page.getByText(tr ? "(%1 daha az hata)" : "(1% less error)"),
        ).toBeVisible();
    });

    test(`a single day with no plant plan names that day in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: date,
            end_date: date,
            plan_comparison: { ...summary, availability: "missing_plan" },
            days: [{ ...scoredDay, plan_comparison: null }],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(comparison);
        await expect(
            page.getByText(
                tr
                    ? "Bu gün için santral planı (KGÜP) bulunamadı."
                    : "No plant plan (KGÜP) is available for this day.",
                { exact: true },
            ),
        ).toBeVisible();
    });

    for (const basis of ["unconfirmed", "after cutoff"] as const) {
        test(`the plant plan values remain visible with ${basis} in ${language}`, async ({
            page,
        }) => {
            await mockHourlyComparison(page, language, "viewer", () => ({
                ...hourlyComparison(),
                start_date: date,
                end_date: date,
                requested_days: 1,
                plan_comparison: summary,
                days: [
                    {
                        ...scoredDay,
                        plan_comparison: {
                            ...plan,
                            measurement_basis_matches: basis !== "unconfirmed",
                            forecast_slot_at: null,
                            plan_error_mwh:
                                basis === "unconfirmed" ? null : 10.94,
                            forecast_hourly_mae_mwh: null,
                            plan_hourly_mae_mwh: null,
                            matched_hours: 0,
                        },
                    },
                ],
            }));
            await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
            await page.goto(`${comparison}&start=${date}&end=${date}`);
            await expect(
                page.locator(".comparison-totals tbody tr").last(),
            ).toContainText(tr ? "179,69" : "179.69");
            await expect(
                page.locator(".comparison-hours tbody td:nth-child(4)").first(),
            ).toContainText(tr ? "0,27" : "0.27");
            await expect(
                page.locator(
                    ".comparison-hours strong,.comparison-totals strong",
                ),
            ).toHaveCount(0);
            await expect(
                page.getByText(
                    tr
                        ? "Bu gün Pyracast planla karşılaştırılmadı."
                        : "Pyracast was not compared with the plan on this day.",
                ),
            ).toHaveCount(basis === "unconfirmed" ? 0 : 1);
        });
    }
}

for (const availability of [
    "missing_mapping",
    "missing_plan",
    "not_applicable",
] as const) {
    test(`comparison retains its forecast when plan availability is ${availability}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, "en", "viewer", () => ({
            ...hourlyComparison(),
            plan_comparison: {
                ...summary,
                availability,
                compared_hour_days: 0,
            },
        }));
        await page.goto(`${comparison}&start=2026-11-09&end=${methodDate}`);
        await expect(page.locator(".comparison-list thead")).toHaveText(
            /Average hourly error \(MW\).*Pyracast − actual \(MWh\)/s,
        );
        await expect(
            page.getByText(
                "No plant plan (KGÜP) is available for these dates.",
            ),
        ).toHaveCount(availability === "missing_plan" ? 1 : 0);
    });
}
