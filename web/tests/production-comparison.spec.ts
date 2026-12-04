import { expect, test } from "./support/test";
import type { Locator, Page } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { accessibilityViolations } from "./support/accessibility";
import {
    answer,
    firstAccount,
    missingPerformanceDay,
    mockApi,
    sessionIdentity,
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
    await expect(
        comparison.getByText("Forecast error rate", { exact: true }),
    ).toHaveCount(0);
    await expect(
        comparison.getByText("Absolute error as % of production", {
            exact: true,
        }),
    ).toHaveCount(0);
    const row = comparison.getByRole("row", { name: /^11 Nov 2026/ });
    await expect(row.locator("th, td")).toHaveText([
        /11 Nov 2026.*10 Nov 2026, 09:00/s,
        "10.00",
        "12.00",
        "+2.00",
    ]);
    const table = comparison.getByRole("table");
    const chart = comparison.getByRole("img", {
        name: "Absolute error by day",
        exact: true,
    });
    const chartLabels = chart.locator("..");
    await expect(chartLabels.locator("time")).toHaveText(["Nov 10", "Nov 11"]);
    await expect(chartLabels.locator(".comparison-chart-value")).toHaveText([
        "0.00",
        "2.00",
    ]);
    const chartOnPhone = (await chart.boundingBox())!;
    expect(chartOnPhone.y + chartOnPhone.height).toBeLessThanOrEqual(
        (await table.boundingBox())!.y,
    );
    await expect(table.getByRole("columnheader")).toHaveText([
        "Date",
        "Actual (MWh)",
        "Pyracast (MWh)",
        "Forecast − actual (MWh)",
    ]);
    const scroll = table.locator("..");
    const visible = await scroll.boundingBox();
    for (const name of ["Pyracast (MWh)", "Forecast − actual (MWh)"]) {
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
    ).toHaveCount(0);
    await page.setViewportSize({ width: 1280, height: 900 });
    const chartOnDesktop = (await chart.boundingBox())!;
    const tableOnDesktop = (await table.boundingBox())!;
    expect(chartOnDesktop.x + chartOnDesktop.width).toBeLessThanOrEqual(
        tableOnDesktop.x,
    );
    expect(chartOnDesktop.y).toBeLessThan(
        tableOnDesktop.y + tableOnDesktop.height,
    );
});

test.describe("forecast error rate on a touch device", () => {
    test.use({ hasTouch: true });
    for (const { actual, forecast, ratio, shown } of [
        { actual: 10, forecast: 15, ratio: 1 / 3, shown: "%33,3" },
        { actual: 10, forecast: 9.995, ratio: 0.0005, shown: "<%0,1" },
        { actual: 10, forecast: 10, ratio: 0, shown: "%0" },
        { actual: 0.005, forecast: 10, ratio: 0.9995, shown: ">%99,9" },
        { actual: 0, forecast: 10, ratio: 1, shown: "%100" },
        { actual: 0, forecast: 0, ratio: null, shown: "—" },
    ]) {
        test(`the Turkish single-day comparison shows ${shown}`, async ({
            page,
        }) => {
            const date = "2026-11-11";
            await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
            await page.setViewportSize({ width: 320, height: 844 });
            await mockApi(page);
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { ...sessionIdentity(firstAccount), language: "tr" },
                }),
            );
            await page.route("**/plants/21/performance/**", (route) =>
                route.fulfill({
                    json: answer("PerformanceOutput", {
                        ...methodComparison(),
                        start_date: date,
                        end_date: date,
                        requested_days: 1,
                        matched_days: 1,
                        daily_energy_difference_ratio: ratio,
                        days: [
                            {
                                date,
                                status: "matched",
                                measured_energy_mwh: actual,
                                predicted_energy_mwh: forecast,
                                error_mwh: forecast - actual,
                                hours: [],
                            },
                        ],
                    }),
                }),
            );
            await page.goto(`${plantPath}/production/?view=comparison`);
            await expect(
                page
                    .locator(".stat")
                    .filter({ hasText: "Tahmin hata oranı" })
                    .locator("strong"),
            ).toHaveText(shown);
            const help = page.getByRole("button", {
                name: "Tahmin hata oranı nasıl hesaplanır?",
            });
            const card = page.locator(".comparison-error-rate");
            const description = page.getByText(
                ratio === null
                    ? "Karşılaştırılan tüm günlerde gerçekleşen üretim ve tahmin sıfır."
                    : "Karşılaştırılan günlerdeki mutlak farkların toplamını, her gün için tahmin ile gerçekleşen üretimden büyük olan değerlerin toplamına böleriz.",
                { exact: true },
            );
            await expect(description).toBeHidden();
            const cardPosition = (await card.boundingBox())!;
            await help.tap();
            await expect(description).toBeVisible();
            expect(await card.boundingBox()).toMatchObject({
                width: cardPosition.width,
                height: cardPosition.height,
            });
            const popup = (await description.boundingBox())!;
            expect(popup.width).toBeGreaterThan(cardPosition.width);
            expect(popup.x).toBeGreaterThanOrEqual(0);
            expect(popup.x + popup.width).toBeLessThanOrEqual(320);
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(320);
            await help.tap();
            await expect(description).toBeHidden();
        });
    }
});

test("the quick periods end yesterday in the plant's time zone", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T22:30:00Z"));
    await mockApi(page);
    const requests: string[] = [];
    await page.route("**/plants/21/performance/**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        requests.push(query.toString());
        const response = methodComparison();
        return route.fulfill({
            json: {
                ...response,
                start_date: query.get("start_date") ?? "2026-11-12",
                end_date: query.get("end_date") ?? "2026-11-12",
                ...(!query.has("start_date") && {
                    days: [{ ...response.days![1], date: "2026-11-12" }],
                    requested_days: 1,
                    matched_days: 1,
                    daily_energy_difference_ratio: 1 / 6,
                }),
            },
        });
    });
    const comparison = await openComparison(page);
    const range = comparison.getByLabel("Date range", { exact: true });
    await expect(range).toHaveValue("yesterday");
    await expect(range.getByRole("option")).toHaveText([
        "Yesterday",
        "Last 7 days",
        "Last 30 days",
        "Last calendar month",
        "Custom range",
    ]);
    await expect(
        comparison.getByRole("status").filter({ hasText: "12 Nov 2026" }),
    ).toBeVisible();
    await expect(
        comparison.locator(".stat:not(.comparison-error-rate)"),
    ).toHaveText([
        "Actual production10.00 MWh",
        "Pyracast12.00 MWh",
        "Forecast − actual+2.00 MWh",
    ]);
    await expect(
        comparison.locator(".comparison-error-rate strong"),
    ).toHaveText("16.7%");
    expect(requests).toEqual(["plan_mode=automatic"]);
    await expect(comparison.getByLabel("Start date")).toHaveCount(0);
    await range.focus();
    await range.press("ArrowDown");
    await expect(range).toHaveValue("last_week");
    await expect(range).toBeFocused();
    await expect(page).toHaveURL(/start=2026-11-06&end=2026-11-12/);
    await range.selectOption("last_month");
    await expect(
        comparison.getByRole("table", {
            name: "14 Oct 2026 – 12 Nov 2026",
            exact: true,
        }),
    ).toBeVisible();
    expect(requests.slice(-2)).toEqual([
        "start_date=2026-11-06&end_date=2026-11-12&plan_mode=automatic",
        "start_date=2026-10-14&end_date=2026-11-12&plan_mode=automatic",
    ]);
    await page.reload();
    await expect(range).toHaveValue("last_month");
});

test("a one-year custom period paginates the daily table without hiding forecast-only days", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page);
    const baseline = methodComparison();
    const start = "2024-02-29";
    const end = "2025-02-28";
    await page.route("**/plants/21/performance/**", (route) => {
        if (
            new URL(route.request().url()).searchParams.get("start_date") !==
            start
        )
            return route.fulfill({ json: baseline });
        const days = Array.from({ length: 366 }, (_, index): PerformanceDay => {
            const date = new Date(Date.UTC(2024, 1, 29 + index))
                .toISOString()
                .slice(0, 10);
            return {
                ...baseline.days![1]!,
                date,
                issue: null,
                forecast_slot_at: index === 0 ? "2024-02-28T06:00:00Z" : null,
                hours: [],
                ...(index === 0 && {
                    status: "missing",
                    reason: "incomplete_or_invalid_day",
                    measured_energy_mwh: null,
                    error_mwh: null,
                }),
                ...(index === 1 && {
                    status: "missing",
                    reason: "forecast_not_available",
                    predicted_energy_mwh: null,
                    error_mwh: null,
                }),
            };
        });
        return route.fulfill({
            json: {
                ...baseline,
                start_date: start,
                end_date: end,
                days,
                matched_days: 364,
                requested_days: 366,
            },
        });
    });
    await page.goto(`${plantPath}/production/?view=comparison`);
    const range = page.getByLabel("Date range", { exact: true });
    await range.selectOption("custom_range");
    await expect(range).toHaveValue("custom_range");
    await page.getByLabel("Start date").fill(start);
    await page.getByLabel("End date").fill("2025-03-01");
    await page.getByRole("button", { name: "Show", exact: true }).click();
    await expect(page.getByLabel("End date")).toHaveAttribute(
        "aria-invalid",
        "true",
    );
    await page.getByLabel("End date").fill(end);
    await page.getByRole("button", { name: "Show", exact: true }).click();
    await expect(page).toHaveURL(new RegExp(`start=${start}&end=${end}`));
    const table = page.getByRole("table", {
        name: "29 Feb 2024 – 28 Feb 2025",
    });
    await expect(table.getByRole("row")).toHaveCount(31);
    await expect(
        table.getByRole("row", { name: /^29 Feb 2024/ }).locator("th, td"),
    ).toHaveText([/29 Feb 2024.*28 Feb 2024, 09:00/s, "—", "12.00", "—"]);
    await expect(
        table.getByRole("row", { name: /^1 Mar 2024/ }).locator("th, td"),
    ).toHaveText(["1 Mar 2024", "10.00", "—", "—"]);
    const next = page.getByRole("button", { name: "Next page" });
    await next.press("Enter");
    await expect(next).toBeFocused();
    await expect(
        page.getByRole("status").filter({ hasText: "Days 31–60 of 366" }),
    ).toBeVisible();
    await expect(
        table.getByRole("row", { name: /^30 Mar 2024/ }),
    ).toBeVisible();
    await expect(table.getByRole("row", { name: /^29 Feb 2024/ })).toHaveCount(
        0,
    );
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(390);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("Excel uses the shown range and chosen update time and can retry without moving focus", async ({
    page,
}) => {
    await mockHourlyComparison(page, "tr", "viewer");
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(firstAccount),
                language: "tr",
                session_tag: firstAccount.tag,
            },
        }),
    );
    const release = Promise.withResolvers<void>();
    let accesses = 0;
    const permission = "Bu santrale erişim izniniz yok.";
    const filename =
        "pyracast-east_array-2026-11-09-2026-11-11-karsilastirma.xlsx";
    const payload = Buffer.from("mock-workbook");
    await page.route("**/plants/21/performance/export/**", async (route) => {
        accesses++;
        const request = route.request();
        expect(new URL(request.url()).searchParams.toString()).toBe(
            "start_date=2026-11-09&end_date=2026-11-11&forecast_time=08%3A50&plan_mode=automatic",
        );
        expect(request.headers()["accept-language"]).toBe("tr");
        expect(request.headers()["x-session-tag"]).toBe(firstAccount.tag);
        if (accesses === 1) {
            await release.promise;
            return route.fulfill({
                contentType: "text/html",
                body: "<p>Invalid response</p>",
            });
        }
        if (accesses === 2)
            return route.fulfill({
                status: 403,
                json: errorBody("permission_denied", permission),
            });
        if (accesses === 3) return route.abort("internetdisconnected");
        return route.fulfill({
            contentType:
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers: {
                "Content-Disposition": `attachment; filename="${filename}"`,
            },
            body: payload,
        });
    });
    await page.goto(
        `${plantPath}/production/?view=comparison&start=2026-11-09&end=2026-11-11&time=08%3A50&day=2026-11-10`,
    );
    const button = page.getByRole("button", {
        name: "Excel indir",
        exact: true,
    });
    await expect(button).toBeVisible();
    const result = page.locator(".comparison-result-bar");
    const position = await result.boundingBox();
    await button.press("Enter");
    await expect(button).toBeFocused();
    await expect(button).toHaveAttribute("aria-disabled", "true");
    await expect(
        page
            .getByRole("status")
            .filter({ hasText: "Excel dosyası hazırlanıyor…" }),
    ).toHaveText("Excel dosyası hazırlanıyor…");
    expect(await result.boundingBox()).toEqual(position);
    await button.press("Enter");
    release.resolve();
    const error = page.getByRole("main").getByRole("alert");
    await expect(error).toHaveText("Bir sorun oluştu. Tekrar deneyin.");
    await expect(error).toBeVisible();
    expect(accesses).toBe(1);
    await expect(button).toBeFocused();

    await button.press("Enter");
    await expect(error).toHaveText(permission);
    await expect(button).toBeFocused();
    await button.press("Space");
    await expect(error).toHaveText(
        "Pyracast'e ulaşılamadı. Bağlantınızı kontrol edip tekrar deneyin.",
    );
    await expect(button).toBeFocused();

    const download = page.waitForEvent("download");
    await button.press("Enter");
    const file = await download;
    expect(file.suggestedFilename()).toBe(filename);
    expect(await readFile(await file.path())).toEqual(payload);
    await expect(
        page
            .getByRole("status")
            .filter({ hasText: "Excel dosyası indirilmeye başladı." }),
    ).toHaveText("Excel dosyası indirilmeye başladı.");
    expect(await result.boundingBox()).toEqual(position);
    await expect(error).toBeEmpty();
    await expect(button).toBeEnabled();
    await expect(button).toBeFocused();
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
                daily_energy_difference_ratio: 1 / 6,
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
    expect(query).toBe("?plan_mode=automatic");
    await comparison
        .getByLabel("Date range", { exact: true })
        .selectOption("last_month");
    await expect
        .poll(() => query)
        .toBe("?start_date=2026-10-12&end_date=2026-11-10&plan_mode=automatic");
    await expect(comparison.getByText("Advanced", { exact: true })).toHaveCount(
        0,
    );
    await expect(comparison.getByRole("row")).toHaveCount(9);
    await expect(
        comparison.locator(".stat").filter({ hasText: "Forecast error rate" }),
    ).toContainText("16.7%");
    const help = comparison.getByRole("button", {
        name: "How is the forecast error rate calculated?",
    });
    const description = comparison.getByText(
        "For the days compared, divide the total absolute difference by the sum of each day’s larger value (actual or forecast).",
        { exact: true },
    );
    await expect(description).toBeHidden();
    await help.press("Enter");
    await expect(description).toBeVisible();
    await expect(help).toHaveAccessibleDescription(
        await description.innerText(),
    );
    await help.press("Escape");
    await expect(description).toBeHidden();
    await expect(help).toBeFocused();
    await expect(comparison.locator(".stat")).toHaveCount(4);
    await expect(comparison.getByText(/Days not compared/)).toHaveText([
        "Days not compared (22)",
    ]);
    await expect(
        comparison.locator(".stat").filter({
            hasText: "Average daily difference",
        }),
    ).toHaveText("Average daily difference+2.00 MWhForecast too high");
    await comparison
        .getByLabel("Date range", { exact: true })
        .selectOption("custom_range");
    await expect(
        comparison.getByLabel("Start date"),
    ).toHaveAccessibleDescription("Up to one year.");
    for (const name of ["Pyracast (MWh)", "Forecast − actual (MWh)"])
        await expect(
            comparison.getByRole("columnheader", { name, exact: true }),
        ).toBeVisible();
    await expect(
        comparison.getByRole("table", {
            name: "12 Oct 2026 – 10 Nov 2026",
        }),
    ).toBeVisible();
    await expect(
        comparison
            .getByRole("rowheader")
            .filter({ hasText: /2026.*Provisional/s }),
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
    await comparison
        .getByLabel("Date range", { exact: true })
        .selectOption("custom_range");
    const start = comparison.getByLabel("Start date");
    const end = comparison.getByLabel("End date");
    const limit = comparison.getByText("Up to one year.", { exact: true });
    await expect(start).toHaveAccessibleDescription("Up to one year.");
    await expect(end).toHaveAccessibleDescription("Up to one year.");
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
    await expect(
        comparison.getByRole("button", { name: "Download Excel", exact: true }),
    ).toBeVisible();
    await expect(comparison.getByRole("listitem")).toHaveText([
        `No forecast to compare for this day: ${Array.from(
            { length: 30 },
            (_, index) => shownDay(index),
        ).join(", ")}`,
    ]);
});

test("the comparison toolbar aligns on desktop and wraps inside a narrow phone", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: { ...methodComparison(), forecast_times: ["09:50", "08:50"] },
        }),
    );
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto(`${plantPath}/production/?view=comparison`);
    const range = page.getByLabel("Date range", { exact: true });
    const time = page.getByLabel("Forecast time", { exact: true });
    const download = page.getByRole("button", {
        name: "Download Excel",
        exact: true,
    });
    await expect(download).toBeVisible();
    const desktop = await Promise.all(
        [range, time, download].map((control) => control.boundingBox()),
    );
    const [desktopRange, desktopTime, desktopDownload] = desktop;
    expect(desktopRange!.x + desktopRange!.width).toBeLessThanOrEqual(
        desktopTime!.x,
    );
    expect(desktopTime!.x + desktopTime!.width).toBeLessThanOrEqual(
        desktopDownload!.x,
    );
    expect(desktopRange!.y + desktopRange!.height).toBeCloseTo(
        desktopTime!.y + desktopTime!.height,
        0,
    );
    expect(desktopTime!.y + desktopTime!.height).toBeCloseTo(
        desktopDownload!.y + desktopDownload!.height,
        0,
    );

    await page.setViewportSize({ width: 320, height: 844 });
    const phone = await Promise.all(
        [range, time, download].map((control) => control.boundingBox()),
    );
    const [phoneRange, phoneTime, phoneDownload] = phone;
    expect(phoneRange!.y + phoneRange!.height).toBeLessThanOrEqual(
        phoneTime!.y,
    );
    expect(phoneTime!.x + phoneTime!.width).toBeLessThanOrEqual(
        phoneDownload!.x,
    );
    expect(phoneDownload!.x + phoneDownload!.width).toBeCloseTo(
        phoneRange!.x + phoneRange!.width,
        0,
    );
    expect(phoneTime!.y + phoneTime!.height).toBeCloseTo(
        phoneDownload!.y + phoneDownload!.height,
        0,
    );
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(320);
});

test("a long Turkish date range and its editor fit a narrow phone", async ({
    page,
}) => {
    await page.setViewportSize({ width: 320, height: 844 });
    await mockHourlyComparison(page, "tr", "viewer", () => ({
        ...hourlyComparison(),
        start_date: "2025-12-31",
        end_date: "2026-09-30",
        forecast_times: [],
        days: [],
        matched_days: 0,
        requested_days: 274,
    }));
    await page.goto(
        `${plantPath}/production/?view=comparison&start=2025-12-31&end=2026-09-30`,
    );
    const range = page.getByRole("combobox", {
        name: "Tarih aralığı",
        exact: true,
    });
    await expect(range.locator("option:checked")).toHaveText(
        "31 Ara 2025 – 30 Eyl 2026",
    );
    const download = page.getByRole("button", {
        name: "Excel indir",
        exact: true,
    });
    await expect(download).toBeVisible();
    const rangeBox = (await range.boundingBox())!;
    const downloadBox = (await download.boundingBox())!;
    expect(rangeBox.y + rangeBox.height).toBeLessThanOrEqual(downloadBox.y);
    expect(rangeBox.x + rangeBox.width).toBeCloseTo(
        downloadBox.x + downloadBox.width,
        0,
    );
    await range.selectOption("custom_range");
    const start = page.getByLabel("Başlangıç tarihi", { exact: true });
    const end = page.getByLabel("Bitiş tarihi", { exact: true });
    await expect(start).toHaveValue("2025-12-31");
    await expect(end).toHaveValue("2026-09-30");
    const startBox = (await start.boundingBox())!;
    const endBox = (await end.boundingBox())!;
    expect(startBox.y + startBox.height).toBeLessThanOrEqual(endBox.y);
    for (const box of [startBox, endBox]) {
        expect(box.x).toBeGreaterThanOrEqual(0);
        expect(box.x + box.width).toBeLessThanOrEqual(320);
    }
    await page.getByRole("button", { name: "Göster", exact: true }).click();
    await expect(range).toHaveValue("applied_custom");
    await expect(range).toBeFocused();
    await expect(start).toBeHidden();
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(320);
});

test("the forecast time select matches the date width and fills its row on a phone", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await mockApi(page);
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
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto(`${plantPath}/forecast/?date=2026-11-11`);
    const date = page.getByLabel("Forecast date", { exact: true });
    const select = page.getByLabel("Forecast time", { exact: true });
    await expect(select).toBeVisible();
    expect((await select.boundingBox())!.width).toBeCloseTo(
        (await date.boundingBox())!.width,
        0,
    );
    await page.setViewportSize({ width: 390, height: 844 });
    const row = await page.locator(".plant-forecast-controls").boundingBox();
    expect((await select.boundingBox())!.width).toBeCloseTo(row!.width, 0);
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
    await page
        .locator("summary")
        .getByText("Hourly comparison", { exact: true })
        .click();
    const download = page.getByRole("button", {
        name: "Download Excel",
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
        "Pyracast (MWh)",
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
            .getByRole("rowheader")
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
