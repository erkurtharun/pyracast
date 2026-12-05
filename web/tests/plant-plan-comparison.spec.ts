import { accessibilityViolations } from "./support/accessibility";
import {
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import { missingPerformanceDay } from "./support/workspace";

const comparison = `${plantPath}/production/?view=comparison`;
const singleDay = `${comparison}&start=${methodDate}&end=${methodDate}`;
const plantPlan = {
    source: "epias_first_kgup" as const,
    measurement_basis_matches: true,
    forecast_slot_at: "2026-11-09T05:50:00Z",
    forecast_calculated_at: "2026-11-12T08:00:00Z",
    forecast_configuration_assumed: true,
    matched_hours: 2,
    planned_hours: 2,
    planned_energy_mwh: 20,
    hours: [
        {
            start: `${methodDate}T03:00:00Z`,
            end: `${methodDate}T04:00:00Z`,
            planned_energy_mwh: 0,
            actual_energy_mwh: 2,
            forecast_energy_mwh: 0,
            provisional_production: false,
        },
        {
            start: `${methodDate}T04:00:00Z`,
            end: `${methodDate}T05:00:00Z`,
            planned_energy_mwh: 11,
            actual_energy_mwh: 8,
            forecast_energy_mwh: 9,
            provisional_production: false,
        },
    ],
};
const summary = {
    mode: "automatic",
    source: "epias_first_kgup",
    availability: "available",
    planned_hours: 2,
    matched_hours: 2,
    historical_assumed_days: 1,
    absolute_error_reduction_mwh: 2,
    plan_absolute_error_mwh: 5,
    forecast_absolute_error_mwh: 3,
} as const;
const unavailableSummary = {
    ...summary,
    incompatible_plan_days: 1,
    matched_hours: 0,
    absolute_error_reduction_mwh: null,
    plan_absolute_error_mwh: null,
    forecast_absolute_error_mwh: null,
};
const unverifiedPlan = {
    ...plantPlan,
    measurement_basis_matches: false,
    matched_hours: 0,
};
const labels = {
    en: {
        article: "Plant plan comparison",
        verdict: "With Pyracast, deviation was 2.00 MWh lower",
        coverage: "2 of 4 planned daylight hours compared.",
        hiddenCopy: /planned daylight hour|verified common basis|With Pyracast/,
        basis: "verified common basis",
        planLine: "Forecast compared with plan:",
        planLabel: "Plant plan (KGÜP)",
        dayLabel: "Day",
        resultLine: "Forecast time:",
        timestamp: "9 Nov 2026,",
        earlier: "10 Nov 2026",
        latest: "11 Nov 2026",
        first: "9 Nov 2026",
        planTotal: "20.00",
        actual: "2.00",
        planZero: "0.00",
        missing: "No value.",
    },
    tr: {
        article: "Santral planıyla karşılaştırma",
        verdict: "Pyracast ile sapma 2,00 MWh daha düşük",
        coverage: "Plandaki 4 gündüz saatinden 2 saat karşılaştırıldı.",
        hiddenCopy: /gündüz saatinden|ortak ölçüm esası|Pyracast ile/,
        basis: "ortak ölçüm esası",
        planLine: "Planla karşılaştırılan tahmin:",
        planLabel: "Santral planı (KGÜP)",
        dayLabel: "Gün",
        resultLine: "Tahmin saati:",
        timestamp: "9 Kasım 2026,",
        earlier: "10 Kasım 2026",
        latest: "11 Kasım 2026",
        first: "9 Kasım 2026",
        planTotal: "20,00",
        actual: "2,00",
        planZero: "0,00",
        missing: "Değer yok.",
    },
};

test("KGÜP adds its daylight hours without changing the selected Pyracast forecast", async ({
    page,
}) => {
    await page.setViewportSize({ width: 360, height: 800 });
    const requests = await mockHourlyComparison(
        page,
        "tr",
        "admin",
        (query) => {
            const data = hourlyComparison();
            const current = data.days.at(-1)!;
            const first = current.hours[0]!;
            const second = current.hours[1]!;
            const time = query.get("forecast_time");
            const forecast = time === "08:50" ? 18 : time === "16:00" ? 22 : 20;
            const reference =
                time === "08:50"
                    ? "2026-11-10T05:50:00Z"
                    : time === "16:00"
                      ? "2026-11-10T13:00:00Z"
                      : "2026-11-10T06:00:00Z";
            return {
                ...data,
                start_date: methodDate,
                end_date: methodDate,
                requested_days: 1,
                matched_days: 1,
                matched_hours: 2,
                hourly_mae_mwh: (forecast - 7) / 2,
                forecast_times: ["08:50", "16:00"],
                days: [
                    {
                        ...current,
                        forecast_slot_at: reference,
                        provisional_production: false,
                        measured_energy_mwh: 17,
                        predicted_energy_mwh: forecast + 6,
                        error_mwh: forecast - 11,
                        plan_comparison: {
                            ...plantPlan,
                            forecast_calculated_at: time
                                ? plantPlan.forecast_calculated_at
                                : null,
                            forecast_configuration_assumed: time !== null,
                            matched_hours:
                                time === "16:00" ? 0 : plantPlan.matched_hours,
                        },
                        hours: [
                            {
                                ...first,
                                measured_energy_mwh: 8,
                                predicted_energy_mwh: forecast,
                                error_mwh: forecast - 8,
                            },
                            second,
                        ],
                    },
                ],
                plan_comparison:
                    time === "16:00"
                        ? {
                              ...summary,
                              matched_hours: 0,
                              absolute_error_reduction_mwh: null,
                              plan_absolute_error_mwh: null,
                              forecast_absolute_error_mwh: null,
                          }
                        : summary,
            };
        },
    );
    await page.goto(
        `${singleDay}&time=08%3A50&plan_source=company&plan_mode=historical`,
    );

    const time = page.getByRole("combobox", { name: "Tahmin saati" });
    const report = page.getByRole("article", {
        name: "Santral planıyla karşılaştırma",
    });
    const table = page.getByRole("table");
    const rows = table.locator("tbody tr");
    await expect(time).toHaveValue("08:50");
    await expect(table).toHaveCount(1);
    await expect(table.locator("caption")).toHaveText("11 Kasım 2026");
    await expect(
        page
            .getByRole("status")
            .getByText("Tahmin saati: 10 Kasım 2026, 08:50"),
    ).toBeVisible();
    await expect(
        table.getByRole("columnheader", {
            name: "Santral planı (KGÜP), MWh",
            exact: true,
        }),
    ).toBeVisible();
    await expect(table.getByRole("columnheader")).toHaveText([
        "Saat",
        "Gerçekleşen (MWh)",
        "Pyracast (MWh)",
        "Santral planı (KGÜP), MWh",
        "Tahmin − gerçekleşen (MWh)",
    ]);
    await expect(rows.getByRole("rowheader")).toHaveText([
        "06:00–07:00",
        "07:00–08:00",
        "08:00–09:00",
    ]);
    await expect(rows.nth(0).locator("td")).toHaveText([
        "2,00",
        /—/,
        "0,00",
        /—/,
    ]);
    await expect(rows.nth(1).locator("td")).toHaveText([
        "8,00",
        "18,00",
        "11,00",
        "+10,00",
    ]);
    await expect(rows.nth(2).locator("td").nth(2)).toContainText("Değer yok.");
    await expect(
        page.locator(".stat").filter({ hasText: "Santral planı (KGÜP)" }),
    ).toContainText("20,00");
    await expect(report).toContainText(
        "Pyracast ile sapma 2,00 MWh daha düşük",
    );
    await expect(report).toContainText(
        "Plandaki 2 gündüz saatinden 2 saat karşılaştırıldı.",
    );
    const replay = report.getByText(/sonradan hesaplandı/);
    const configuration = report.getByText(/kayıtlı en eski ayarları/);
    await expect(replay).toHaveCount(0);
    await expect(configuration).toHaveCount(0);
    await expect(
        report.getByText("Nasıl hesaplanır?", { exact: true }),
    ).toHaveCount(0);
    await time.focus();
    await page.keyboard.press("Tab");
    await expect(
        page.getByRole("button", { name: "Excel indir" }),
    ).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(
        page
            .locator("summary")
            .getByText("Saatlik karşılaştırma", { exact: true }),
    ).toBeFocused();

    await table.evaluate((element) => {
        element.style.minWidth = "480px";
    });
    const scroll = page.getByRole("region", { name: "Saatlik karşılaştırma" });
    await expect(scroll).toHaveAttribute("tabindex", "0");
    await page.keyboard.press("Tab");
    await expect(scroll).toBeFocused();
    await page.keyboard.press("ArrowRight");
    await expect
        .poll(() => scroll.evaluate((element) => element.scrollLeft))
        .toBeGreaterThan(0);
    await table.evaluate((element) => {
        element.style.removeProperty("min-width");
    });
    await expect(
        page.getByRole("combobox", {
            name: /Plan kaynağı|Pyracast tahmini/,
        }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: /planı yükle/i }),
    ).toHaveCount(0);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(360);
    expect(await accessibilityViolations(page)).toEqual([]);

    await time.selectOption("");
    await expect(rows.nth(1).locator("td").nth(1)).toHaveText("20,00");
    await expect(replay).toHaveCount(0);
    await expect(configuration).toHaveCount(0);
    await expect(page).not.toHaveURL(/plan_source|plan_mode|[?&]time=/);
    await time.selectOption("16:00");
    await expect(rows.nth(1).locator("td").nth(1)).toHaveText("22,00");
    await expect(report.getByText("Pyracast mutlak sapması")).toHaveCount(0);
    await expect(replay).toHaveCount(0);
    await expect(configuration).toHaveCount(0);
    await expect(report).toContainText(
        "Plandaki 2 gündüz saatinden 0 saat karşılaştırıldı.",
    );
    expect(requests.map((request) => Object.fromEntries(request))).toEqual([
        {
            start_date: methodDate,
            end_date: methodDate,
            forecast_time: "08:50",
            plan_mode: "automatic",
        },
        {
            start_date: methodDate,
            end_date: methodDate,
            plan_mode: "automatic",
        },
        {
            start_date: methodDate,
            end_date: methodDate,
            forecast_time: "16:00",
            plan_mode: "automatic",
        },
    ]);
});

test("KGÜP shows the verdict in a mix of published and replayed days", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", () => {
        const data = hourlyComparison();
        return {
            ...data,
            days: data.days.map((day) =>
                day.date === "2026-11-09"
                    ? day
                    : {
                          ...day,
                          plan_comparison: {
                              ...plantPlan,
                              matched_hours: 1,
                              forecast_calculated_at:
                                  day.date === methodDate
                                      ? plantPlan.forecast_calculated_at
                                      : null,
                              forecast_issued_at:
                                  day.date === methodDate
                                      ? null
                                      : (day.issue?.issued_at ?? null),
                              forecast_configuration_assumed:
                                  day.date === methodDate,
                          },
                      },
            ),
            plan_comparison: summary,
        };
    });
    await page.goto(comparison);
    const report = page.getByRole("article", { name: "Plant plan comparison" });
    await expect(
        report.getByText(/With Pyracast, deviation was/),
    ).toBeVisible();
    await expect(
        report.getByText(/calculated later using archived weather forecasts/),
    ).toHaveCount(0);
    await expect(
        report.getByText(/earliest saved plant configuration/),
    ).toHaveCount(0);
    await expect(report.getByText("How is this calculated?")).toHaveCount(0);
});

for (const language of ["en", "tr"] as const) {
    const words = labels[language];

    test(`the plan verdict names its forecast when the day has no forecast time in ${language}`, async ({
        page,
    }) => {
        const data = hourlyComparison();
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...data,
            start_date: methodDate,
            requested_days: 1,
            matched_days: 0,
            days: [
                {
                    ...missingPerformanceDay(methodDate),
                    reason: "invalid_forecast_data",
                    measured_energy_mwh: 10,
                    forecast_slot_at: null,
                    issue: null,
                    plan_comparison: plantPlan,
                },
            ],
            plan_comparison: summary,
        }));
        await page.goto(singleDay);
        const report = page.getByRole("article", { name: words.article });
        await expect(
            report.getByText(words.verdict, { exact: true }),
        ).toBeVisible();
        await expect(page.locator(".comparison-result-time")).toHaveCount(0);
        await expect(report.locator("time")).toHaveText(
            `${words.planLine} ${words.timestamp} 08:50`,
        );
    });

    test(`the plan verdict names a different forecast only for a single day in ${language}`, async ({
        page,
    }) => {
        const date = "2026-11-10";
        const differentSlot = "2026-11-09T06:50:00Z";
        const equalSlot = "2026-11-09T08:50:00+03:00";
        await mockHourlyComparison(page, language, "viewer", (query) => {
            const data = hourlyComparison();
            const single = query.get("end_date") === date;
            const selected = {
                ...data.days[1]!,
                forecast_slot_at: query.get("forecast_time")
                    ? equalSlot
                    : differentSlot,
                plan_comparison: plantPlan,
            };
            return {
                ...data,
                start_date: date,
                end_date: single ? date : methodDate,
                requested_days: single ? 1 : 2,
                matched_days: single ? 1 : 2,
                forecast_times: ["08:50"],
                days: single ? [selected] : [selected, data.days[2]!],
                plan_comparison: summary,
            };
        });
        const dated = `${comparison}&start=${date}&end=`;
        const status = page.getByRole("status");
        const report = page.getByRole("article", { name: words.article });
        const verdict = report.getByText(words.verdict, { exact: true });
        const planLine = report.getByText(words.planLine, { exact: false });
        await page.goto(`${dated}${date}`);
        await expect(verdict).toBeVisible();
        await expect(planLine).toHaveText(
            `${words.planLine} ${words.timestamp} 08:50`,
        );
        await expect(report.locator("time")).toHaveAttribute(
            "datetime",
            plantPlan.forecast_slot_at,
        );
        await expect(
            report
                .locator("time")
                .locator(
                    "xpath=ancestor-or-self::p[1]/preceding-sibling::*[1]",
                ),
        ).toHaveText(words.verdict);
        await expect(
            status.getByText(`${words.resultLine} ${words.timestamp} 09:50`),
        ).toBeVisible();

        await page.goto(`${dated}${date}&time=08%3A50`);
        await expect(
            status.getByText(`${words.resultLine} ${words.timestamp} 08:50`),
        ).toBeVisible();
        await expect(verdict).toBeVisible();
        await expect(planLine).toHaveCount(0);

        await page.goto(`${dated}${methodDate}`);
        await expect(verdict).toBeVisible();
        await expect(planLine).toHaveCount(0);
    });

    test(`an unverified KGÜP day keeps its plan total and hours in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            return {
                ...data,
                start_date: methodDate,
                requested_days: 1,
                matched_days: 1,
                days: [
                    { ...data.days.at(-1)!, plan_comparison: unverifiedPlan },
                ],
                plan_comparison: unavailableSummary,
            };
        });
        await page.goto(singleDay);
        const hourly = page.getByRole("table", {
            name: words.latest,
            exact: true,
        });
        await expect(
            page.locator(".stat").filter({ hasText: words.planLabel }),
        ).toContainText(words.planTotal);
        await expect(
            hourly.locator("tbody tr").first().locator("td").nth(2),
        ).toHaveText(words.planZero);
        await expect(
            page.getByRole("article", { name: words.article }),
        ).toHaveCount(0);
        await expect(page.getByText(words.hiddenCopy)).toHaveCount(0);
    });

    test(`only verified KGÜP days contribute to the verdict in ${language}`, async ({
        page,
    }) => {
        const start = "2026-11-10";
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            return {
                ...data,
                start_date: start,
                requested_days: 2,
                matched_days: 2,
                days: [
                    { ...data.days[1]!, plan_comparison: plantPlan },
                    { ...data.days[2]!, plan_comparison: unverifiedPlan },
                ],
                plan_comparison: {
                    ...summary,
                    planned_hours: 4,
                    incompatible_plan_days: 1,
                },
            };
        });
        await page.goto(`${comparison}&start=${start}&end=${methodDate}`);
        const report = page.getByRole("article", { name: words.article });
        await expect(
            report.getByText(words.verdict, { exact: true }),
        ).toBeVisible();
        await expect(
            report.getByText(words.coverage, { exact: true }),
        ).toBeVisible();
        await expect(
            report.getByText(words.basis, { exact: false }),
        ).toHaveCount(0);
    });
    test(`an unverified KGÜP day keeps its daily and hourly table values in ${language}`, async ({
        page,
    }) => {
        const data = hourlyComparison();
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...data,
            matched_days: 2,
            days: [
                ...data.days.slice(0, -1),
                {
                    ...missingPerformanceDay(methodDate),
                    plan_comparison: unverifiedPlan,
                },
            ],
            plan_comparison: unavailableSummary,
        }));
        await page.goto(
            `${comparison}&start=2026-11-09&end=${methodDate}&day=${methodDate}`,
        );
        const daily = page.getByRole("table", {
            name: new RegExp(words.first),
        });
        const row = daily
            .getByRole("row")
            .filter({ has: page.locator(`time[datetime="${methodDate}"]`) });
        await expect(row.getByRole("cell").nth(2)).toHaveText(words.planTotal);
        await expect(
            daily
                .getByRole("row")
                .filter({ has: page.locator('time[datetime="2026-11-10"]') })
                .getByRole("cell")
                .nth(2),
        ).toHaveAttribute("aria-label", words.missing);

        const hourly = page.getByRole("table", {
            name: words.latest,
            exact: true,
        });
        await expect(hourly.locator("tbody tr")).toHaveCount(2);
        const planHeader = hourly.getByRole("columnheader", {
            name: `${words.planLabel}, MWh`,
        });
        await expect(planHeader).toHaveText(`${words.planLabel}, MWh`);
        await expect(planHeader).not.toHaveAttribute("aria-label");
        await expect(
            hourly.locator("tbody tr").first().locator("td"),
        ).toHaveText([words.actual, /—/, words.planZero, /—/]);
        await expect(
            page.getByRole("article", { name: words.article }),
        ).toHaveCount(0);
        await expect(page.getByText(words.hiddenCopy)).toHaveCount(0);
        await expect(daily.getByRole("columnheader").nth(3)).toHaveText(
            `${words.planLabel}, MWh`,
        );
        await page
            .getByRole("combobox", { name: words.dayLabel, exact: true })
            .selectOption("2026-11-10");
        await expect(page).toHaveURL(/day=2026-11-10/);
        await expect(
            page
                .getByRole("table", { name: new RegExp(words.earlier) })
                .locator("tbody tr")
                .first()
                .locator("td")
                .nth(2),
        ).toContainText(words.missing);
    });
}

test("the comparison distinguishes an unmapped plant from a period without KGÜP", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", (query) => ({
        ...hourlyComparison(),
        plan_comparison: {
            ...summary,
            availability: query.has("start_date")
                ? "missing_plan"
                : "missing_mapping",
            planned_hours: 0,
            matched_hours: 0,
        },
    }));
    await page.goto(comparison);
    await expect(page.getByRole("table").first()).toBeVisible();
    await expect(
        page.getByRole("article", { name: "Plant plan comparison" }),
    ).toHaveCount(0);
    await expect(page.getByRole("main")).not.toContainText("EPİAŞ");
    await page
        .getByRole("combobox", { name: "Date range" })
        .selectOption("last_week");
    await expect(
        page.getByText("No plant plan (KGÜP) is available for these dates."),
    ).toBeVisible();
    await expect(
        page.getByRole("columnheader", { name: "Plant plan (KGÜP)" }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("columnheader", { name: "Pyracast (MWh)" }).first(),
    ).toBeVisible();
});

test("a plant outside the KGÜP market keeps the normal forecast comparison", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...hourlyComparison(),
        timezone: "Europe/Berlin",
        plan_comparison: {
            ...summary,
            availability: "not_applicable",
            planned_hours: 0,
            matched_hours: 0,
        },
    }));
    await page.goto(comparison);
    await expect(
        page.getByRole("heading", { name: "Comparison", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("columnheader", { name: "Pyracast (MWh)" }).first(),
    ).toBeVisible();
    await expect(page.getByRole("main")).not.toContainText(/EPİAŞ|KGÜP/);
});
