import { expect, test } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    missingForecast,
    mockRetrospectiveForecast,
    plantPath,
    publishedForecast,
    retrospectiveDate,
    retrospectiveForecast,
} from "./support/forecast-series";
import { mockApi } from "./support/workspace";

const labels = {
    en: {
        heading: "Generation estimate calculated afterwards",
        date: "6 Nov 2026",
        total: "Daily total",
        energy: "22.00 MWh",
        file: "Download CSV",
        chart: "Average power (MW)",
        interval: "Interval",
        time: "Forecast time",
        hourly: "Hourly values",
        halfHourly: "Half-hourly values",
        column: "Estimate calculated afterwards (MWh)",
        issuedDetails:
            /Forecast data:|With outage|Closest to actual|technical details/i,
    },
    tr: {
        heading: "Sonradan hesaplanan üretim tahmini",
        date: "6 Kasım 2026",
        total: "Günlük toplam",
        energy: "22,00 MWh",
        file: "CSV indir",
        chart: "Ortalama güç (MW)",
        interval: "Aralık",
        time: "Tahmin saati",
        hourly: "Saatlik değerler",
        halfHourly: "Yarım saatlik değerler",
        column: "Sonradan hesaplanan tahmin (MWh)",
        issuedDetails:
            /Tahmin verisi:|Kesinti dahil|gerçeğe en yakın|teknik bilgiler/i,
    },
};

const forecastPath = `${plantPath}/forecast/?date=`;

for (const language of ["en", "tr"] as const) {
    const words = labels[language];
    for (const role of ["admin", "viewer"] as const) {
        test(`an estimate has its own day figures for a workspace ${role} in ${language}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width: 390, height: 844 });
            await mockRetrospectiveForecast(page, language, role);
            await page.goto(forecastPath + retrospectiveDate);
            const panel = page.locator("section.panel");
            const heading = panel.getByRole("heading", { name: words.heading });
            await expect(heading).toBeVisible();
            await expect(panel.locator(".section-heading .fine")).toHaveText(
                words.date,
            );
            await expect(panel.locator(".stat")).toContainText(words.total);
            await expect(panel.locator(".stat strong")).toHaveText(
                words.energy,
            );
            await expect(
                page.getByLabel(words.time, { exact: true }),
            ).toHaveCount(0);
            await expect(panel.getByText(words.issuedDetails)).toHaveCount(0);

            const chart = panel.getByRole("img", { name: words.chart });
            const resolution = page.getByLabel(words.interval, { exact: true });
            await resolution.selectOption("60");
            const hourly = panel.getByRole("table", { name: words.hourly });
            await expect(
                hourly.getByRole("columnheader", { name: words.column }),
            ).toBeVisible();
            await expect(chart).toHaveClass("chart outlined");
            const bars = chart.locator(".chart-column > div");
            await expect(bars.nth(0)).toHaveCSS("border-top-width", "2px");
            await expect(bars.nth(0)).toHaveCSS("border-bottom-width", "0px");
            await expect(bars.nth(0)).toHaveCSS(
                "background-color",
                "rgba(0, 0, 0, 0)",
            );
            await expect(bars.nth(1)).toHaveCSS("border-top-width", "0px");

            const download = panel.getByRole("button", { name: words.file });
            for (const width of [390, 1440, 320]) {
                await page.setViewportSize({ width, height: 844 });
                const headingBox = await heading.boundingBox();
                const downloadBox = await download.boundingBox();
                expect(headingBox!.x + headingBox!.width).toBeLessThanOrEqual(
                    width,
                );
                expect(downloadBox!.height).toBeGreaterThanOrEqual(44);
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(width);
            }
            await resolution.selectOption("30");
            await expect(
                panel
                    .getByRole("table", { name: words.halfHourly })
                    .getByRole("row"),
            ).toHaveCount(7);
            expect(await accessibilityViolations(page)).toEqual([]);
        });
    }
}

test("a complete zero estimate shows zero with no outlined generation", async ({
    page,
}) => {
    await mockRetrospectiveForecast(page, "en", "viewer", [0]);
    await page.goto(forecastPath + retrospectiveDate);
    await expect(page.locator(".stat strong")).toHaveText("0.00 MWh");
    const bar = page
        .getByRole("img", { name: labels.en.chart })
        .locator(".chart-column > div");
    await expect(bar).toHaveCSS("border-top-width", "0px");
});

test("full-day half-hour estimate bars fit their columns on phones", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockRetrospectiveForecast(page, "en", "viewer");
    const start = Date.parse(`${retrospectiveDate}T00:00:00+03:00`);
    const halfHour = 30 * 60_000;
    const intervals = Array.from({ length: 48 }, (_, index) => {
        const power = index >= 12 && index < 36 ? 10 : 0;
        return {
            start: new Date(start + index * halfHour).toISOString(),
            end: new Date(start + (index + 1) * halfHour).toISOString(),
            mean_power_mw: power,
            energy_mwh: power / 2,
        };
    });
    await page.route("**/plants/21/forecast/**", async (route) => {
        if (
            new URL(route.request().url()).searchParams.get(
                "resolution_minutes",
            ) !== "30"
        ) {
            await route.fallback();
            return;
        }
        const forecast = retrospectiveForecast(retrospectiveDate, 30);
        await route.fulfill({
            json: {
                ...forecast,
                retrospective: {
                    ...forecast.retrospective,
                    end: new Date(
                        start + intervals.length * halfHour,
                    ).toISOString(),
                    energy_mwh: 120,
                    partial_energy_mwh: 120,
                    intervals,
                },
            },
        });
    });
    await page.goto(forecastPath + retrospectiveDate);
    await page
        .getByLabel(labels.en.interval, { exact: true })
        .selectOption("30");
    await page.getByRole("checkbox", { name: "Show full day" }).check();
    const chart = page.getByRole("img", { name: labels.en.chart });
    const bars = chart.locator(".chart-column > .positive");
    await expect(chart.locator(".chart-column")).toHaveCount(48);
    await expect(bars).toHaveCount(24);
    const minimumInteriorWidth = await bars.evaluateAll((elements) =>
        Math.min(
            ...elements.map((bar) => {
                const style = getComputedStyle(bar);
                return (
                    bar.getBoundingClientRect().width -
                    parseFloat(style.borderLeftWidth) -
                    parseFloat(style.borderRightWidth)
                );
            }),
        ),
    );
    expect(minimumInteriorWidth).toBeGreaterThanOrEqual(1);

    await page.setViewportSize({ width: 320, height: 844 });
    expect(
        await bars.evaluateAll((elements) =>
            elements.every(
                (bar) =>
                    bar.getBoundingClientRect().width <=
                    (bar.parentElement?.getBoundingClientRect().width ?? 0),
            ),
        ),
    ).toBe(true);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(320);
});

test("an estimate with a missing interval shows the missing-data notice and no total", async ({
    page,
}) => {
    await mockRetrospectiveForecast(page, "en", "viewer", [10, null, 12]);
    await page.goto(forecastPath + retrospectiveDate);
    const panel = page.locator("section.panel");
    await expect(
        panel.getByRole("heading", { name: labels.en.heading }),
    ).toBeVisible();
    await expect(
        panel.getByText("Data is missing for some hours.", { exact: true }),
    ).toBeVisible();
    await expect(panel.locator(".stat")).toContainText(labels.en.total);
    await expect(panel.locator(".stat strong")).toHaveText("— MWh");
});

test("an unsupported Best forecast address returns to the Automatic estimate", async ({
    page,
}) => {
    await mockRetrospectiveForecast(page, "en", "viewer");
    await page.goto(`${forecastPath}${retrospectiveDate}&forecast=best`);
    await expect(page).toHaveURL((url) => !url.searchParams.has("forecast"));
    await expect(
        page.getByRole("heading", { name: labels.en.heading }),
    ).toBeVisible();
});

test("issued forecasts take precedence and dates clear the old figures while loading", async ({
    page,
}) => {
    await mockApi(page);
    const firstIssued = "2026-11-05";
    const empty = "2026-11-07";
    const lastIssued = "2026-11-08";
    const replies = new Map(
        [retrospectiveDate, empty, lastIssued].map((date) => [
            date,
            Promise.withResolvers<void>(),
        ]),
    );
    await page.route("**/plants/21/forecast/**", async (route) => {
        const date =
            new URL(route.request().url()).searchParams.get("date") ??
            firstIssued;
        await replies.get(date)?.promise;
        const json =
            date === empty
                ? missingForecast(date)
                : date === retrospectiveDate
                  ? retrospectiveForecast(date, 60)
                  : {
                        ...publishedForecast(60),
                        date,
                        retrospective: retrospectiveForecast(date, 60)
                            .retrospective,
                    };
        await route.fulfill({ json });
    });
    await page.goto(forecastPath + firstIssued);
    const panel = page.locator("section.panel");
    const issuedHeading = panel.getByRole("heading", {
        name: "Generation forecast",
    });
    const estimateHeading = panel.getByRole("heading", {
        name: labels.en.heading,
    });
    const missing = panel.getByText("No forecast data for this day.");
    await expect(issuedHeading).toBeVisible();
    await expect(estimateHeading).toHaveCount(0);
    await expect(
        panel.getByRole("columnheader", { name: labels.en.column }),
    ).toHaveCount(0);
    for (const [date, loaded] of [
        [retrospectiveDate, estimateHeading],
        [empty, missing],
        [lastIssued, issuedHeading],
    ] as const) {
        await page.getByLabel("Forecast date").fill(date);
        try {
            await expect(panel.getByRole("status")).toHaveText(
                "Loading generation forecast…",
            );
            await expect(panel.getByRole("heading")).toHaveCount(0);
            await expect(panel.locator(".stat")).toHaveCount(0);
            await expect(
                panel.getByRole("button", { name: labels.en.file }),
            ).toHaveCount(0);
        } finally {
            replies.get(date)?.resolve();
        }
        await expect(loaded).toBeVisible();
        if (date === retrospectiveDate) {
            await expect(panel.locator(".stat")).toContainText(labels.en.total);
            await expect(panel.locator(".stat strong")).toHaveText(
                labels.en.energy,
            );
        }
    }
    await expect(estimateHeading).toHaveCount(0);
});
