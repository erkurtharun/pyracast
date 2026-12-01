import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    methodDate,
    mockPublishedForecast,
    plantPath,
    publishedForecast,
} from "./support/forecast-series";
import { region } from "./support/workspace";

const labels = {
    en: {
        day: "11 Nov 2026",
        data: "Forecast data: 10 Nov 2026, 09:15",
        total: "12.00 MWh",
        chart: "Average power (MW)",
        interval: "Interval",
        time: "Forecast time",
        hourly: "Hourly values",
        halfHourly: "Half-hourly values",
        table: "Show table",
    },
    tr: {
        day: "11 Kasım 2026",
        data: "Tahmin verisi: 10 Kasım 2026, 09:15",
        total: "12,00 MWh",
        chart: "Ortalama güç (MW)",
        interval: "Aralık",
        time: "Tahmin saati",
        hourly: "Saatlik değerler",
        halfHourly: "Yarım saatlik değerler",
        table: "Tabloyu göster",
    },
};

async function openForecast(page: Page, language: "en" | "tr") {
    await mockPublishedForecast(page, language);
    await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
    return page.locator("section.panel");
}

for (const language of ["en", "tr"] as const) {
    const words = labels[language];

    test(`the published forecast shows both resolutions without a time picker in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const panel = await openForecast(page, language);
        for (const [resolution, table, count] of [
            ["60", words.hourly, 2],
            ["30", words.halfHourly, 3],
        ] as const) {
            await page
                .getByLabel(words.interval, { exact: true })
                .selectOption(resolution);
            await expect(
                panel.getByRole("img", { name: words.chart }),
            ).toBeVisible();
            await expect(panel.locator(".stat strong")).toHaveText(words.total);
            await expect(
                page.getByLabel(words.time, { exact: true }),
            ).toHaveCount(0);
            await panel.getByText(words.table, { exact: true }).click();
            await expect(
                panel.getByRole("table", { name: table }).getByRole("row"),
            ).toHaveCount(count);
        }
        const violations = await accessibilityViolations(page);
        expect(
            violations.filter(
                ({ impact }) => impact === "critical" || impact === "serious",
            ),
        ).toEqual([]);
    });

    test(`the forecast data line shows the published update time in ${language}`, async ({
        page,
    }) => {
        const panel = await openForecast(page, language);
        await expect(panel.locator(".section-heading .fine")).toHaveText([
            words.day,
            words.data,
        ]);
    });

    for (const [day, date] of [
        ["yesterday", "2026-11-09"],
        ["today", "2026-11-10"],
        ["tomorrow", methodDate],
    ]) {
        test(`a missing forecast for ${day} shows one line in ${language}`, async ({
            page,
        }) => {
            await mockPublishedForecast(page, language);
            await page.route("**/plants/21/forecast/**", (route) =>
                route.fulfill({
                    json: {
                        ...publishedForecast(60),
                        date,
                        issue: null,
                        freshness: "missing",
                        unavailable_reason: "forecast_unavailable",
                        result: null,
                    },
                }),
            );
            await page.goto(`${plantPath}/forecast/?date=${date}`);
            await expect(page.locator(".panel .empty")).toHaveText(
                language === "tr"
                    ? "Bu gün için tahmin verisi yok."
                    : "No forecast data for this day.",
            );
            await expect(
                page.getByLabel(words.time, { exact: true }),
            ).toHaveCount(0);
        });
    }

    test(`irradiance keeps its forecast-time options on a published day in ${language}`, async ({
        page,
    }) => {
        await mockPublishedForecast(page, language);
        await page.route("**/regions/11/forecast/**", (route) =>
            route.fulfill({
                json: {
                    date: methodDate,
                    timezone: region.timezone,
                    freshness: "fresh",
                    source_kind: "forecast",
                    selection: {
                        mode: "auto",
                        forecast_id: 3,
                        options: [
                            {
                                forecast_id: 3,
                                fetched_at: "2026-11-10T06:00:00Z",
                            },
                        ],
                    },
                    result: { complete: true, energy_kwh_m2: 4, intervals: [] },
                },
            }),
        );
        await page.goto(
            `${plantPath}/forecast/?date=${methodDate}&view=irradiance`,
        );
        const times = page.getByLabel(words.time, { exact: true });
        await expect(times).toBeVisible();
        await expect(times.locator("option")).toHaveCount(2);
    });

    for (const status of ["estimated", "unknown_impact"] as const) {
        test(`a stale published forecast keeps the ${status === "estimated" ? "outage estimate" : "unknown outage notice"} in ${language}`, async ({
            page,
        }) => {
            await mockPublishedForecast(page, language);
            const forecast = publishedForecast(60);
            const known = status === "estimated";
            await page.route("**/plants/21/forecast/**", (route) =>
                route.fulfill({
                    json: {
                        ...forecast,
                        freshness: "stale",
                        stale_reason: "collection_overdue",
                        outage_scenario: {
                            status,
                            incidents: [],
                            result: {
                                complete: known,
                                energy_mwh: known ? 6 : null,
                                intervals: known
                                    ? forecast.result!.intervals!.map(
                                          (row) => ({
                                              ...row,
                                              mean_power_mw: 6,
                                              energy_mwh: 6,
                                          }),
                                      )
                                    : [],
                            },
                        },
                    },
                }),
            );
            await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
            await expect(
                page.getByText(
                    language === "tr"
                        ? "Daha yeni tahmin verisi alınamadı."
                        : "Newer forecast data was not available.",
                    { exact: true },
                ),
            ).toBeVisible();
            await expect(
                page.getByRole("img", { name: words.chart }),
            ).toBeVisible();
            if (known) {
                await expect(
                    page.locator(".forecast-stats .stat strong"),
                ).toHaveText([
                    words.total,
                    language === "tr" ? "6,00 MWh" : "6.00 MWh",
                ]);
            } else {
                await expect(
                    page.getByText(
                        language === "tr"
                            ? /Kesintinin üretime etkisi bilinmiyor/
                            : /Outage impact is unknown/,
                    ),
                ).toBeVisible();
            }
        });
    }
}
